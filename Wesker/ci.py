"""Wesker CI runner — the next era of mutation testing.

In-process AST mutation engine with:
- 3-layer test discovery (convention → static impact → full fallback)
- Real equivalent mutant detection via boundary input evaluation
- Categorical profiling (VALUE, BOUNDARY, ARITHMETIC, LOGICAL, SWAP, STATE, TYPE, STMT, EXCEPTION,
  DATAFLOW; OUTPUT only under the two-sign policy)
- Clean, progressive terminal output

Zero external dependencies beyond the test framework.

References (in the Detective repository, github.com/rohanvinaik/Detective):
    §4.5, D3  docs/TEST_BASIS.md
"""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import importlib.util
import inspect
import json
import os
import sys
import textwrap
import time
import unittest
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from pathlib import Path
from typing import IO, Any

from Wesker.engine import (
    MEMORY_CUT,
    ORIGINAL_ALSO_FAILS,
    run_function_converged,
)
from Wesker.filter import filter_categories, prioritize_categories
from Wesker.rates import kill_rate, rate_pct
from Wesker.write_authority import WRITE_OUTSIDE_AUTHORITY

# ── ANSI colors for terminal output ──────────────────────────────

_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_DIM = "\033[2m"
_RESET = "\033[0m"

# Disable colors when not a terminal (CI logs, piped output)
if not sys.stderr.isatty() and not os.environ.get("WESKER_COLOR"):
    _GREEN = _RED = _YELLOW = _DIM = _RESET = ""


def _pct_color(pct: int | str) -> str:
    if isinstance(pct, str):  # `none_scored`: no number, so no grade
        return _DIM
    if pct == 100:
        return _GREEN
    if pct >= 80:
        return _YELLOW
    return _RED


# ── Layer 1: Convention-based test discovery ─────────────────────


def _name_matches_convention(
    base,
    base_stripped,
    generated_name,
    name,
    parent_dir,
    parent_qualified,
    partial_stems,
):
    match = (
        # Exact generated name (highest confidence)
        name == generated_name
        # Parent-qualified (wiki/config.py -> test_wiki_config.py)
        or (
            parent_qualified
            and (
                name == f"test_{parent_qualified}.py"
                or name.startswith(f"test_{parent_qualified}_")
            )
        )
        # Exact stem
        or name == f"test_{base}.py"
        or name == f"test_{base_stripped}.py"
        # Prefix match
        or name.startswith((f"test_{base}_", f"test_{base_stripped}_"))
        # Parent dir (extraction/det.py -> test_extraction.py)
        or (parent_qualified and name == f"test_{parent_dir}.py")
        # Contains-stem (test_prescriptive_deterministic.py)
        or f"_{base_stripped}." in name
        or f"_{base_stripped}_" in name
        # Partial stems (query_navigate -> test_navigate.py)
        or any(name == f"test_{s}.py" for s in partial_stems)
        or any(name.startswith(f"test_{s}_") for s in partial_stems)
    )
    return match


def _discover_by_convention(project_root: str, source_file: str) -> list[str]:
    """Find test files by naming convention (fast, high precision)."""
    base = Path(source_file).stem
    base_stripped = base.lstrip("_")
    tests_dir = Path(project_root) / "tests"
    generated_dir = tests_dir / "generated"

    # Path-safe generated test name
    try:
        rel = os.path.relpath(source_file, project_root)
    except ValueError:
        rel = base
    safe = rel.replace(os.sep, "_").replace("/", "_").replace(".", "_")
    safe = safe.removesuffix("_py")
    generated_name = f"test_{safe}.py"

    # Parent-aware matching
    parent_dir = Path(source_file).parent.name
    # Skip qualification for top-level package dirs and src/
    _skip_dirs = {"src"}
    # Auto-detect: if parent is the package root (immediate child of src/), skip
    parent_path = Path(source_file).parent
    if parent_path.parent.name == "src" or parent_dir == "src":
        _skip_dirs.add(parent_dir)
    parent_qualified = f"{parent_dir}_{base}" if parent_dir not in _skip_dirs else None

    # Partial stems for compound names (query_navigate -> query, navigate)
    partial_stems = {p for p in base_stripped.split("_") if len(p) >= 4}

    # Ambiguous stems that exist at multiple paths
    ambiguous_stems = {"config", "base", "__main__", "utils", "helpers"}

    found: list[str] = []
    for search_dir in [tests_dir, generated_dir]:
        if not search_dir.is_dir():
            continue
        for entry in sorted(search_dir.iterdir()):
            if not entry.name.endswith(".py"):
                continue
            name = entry.name
            path_str = str(entry)

            match = _name_matches_convention(
                base,
                base_stripped,
                generated_name,
                name,
                parent_dir,
                parent_qualified,
                partial_stems,
            )

            # Suppress ambiguous bare-stem matches for common names in subdirs: keep one
            # only if it also matches the parent dir or the generated name
            if (
                match
                and parent_qualified
                and base_stripped in ambiguous_stems
                and not (parent_dir in name or name == generated_name)
            ):
                continue

            if match and path_str not in found:
                found.append(path_str)

    return found


# ── Layer 2: Static AST impact analysis ──────────────────────────


def _build_static_impact_map(test_files: list[str]) -> dict[str, list[str]]:
    """Build a map of function_name -> [test_file] by scanning test ASTs.

    Looks for function names referenced in test bodies via ast.Name nodes.
    This catches imports and direct references without executing anything.
    """
    impact: dict[str, set[str]] = {}
    for tf in test_files:
        try:
            with open(tf) as f:
                tree = ast.parse(f.read(), filename=tf)
        except (OSError, SyntaxError):
            continue
        # Collect all Name references in the file
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                impact.setdefault(node.id, set()).add(tf)
            elif isinstance(node, ast.Attribute):
                impact.setdefault(node.attr, set()).add(tf)
    return {k: sorted(v) for k, v in impact.items()}


def _impact_lookup_keys(func_name: str) -> tuple[str, ...]:
    """The identifier keys a test may reference ``func_name`` under, for the static impact map.

    The map (:func:`_build_static_impact_map`) keys on BARE ast identifiers — a ``Name``
    (``free_tier``, ``Basket``) or an ``Attribute`` (``.tier``). A METHOD target, however, arrives
    here as a DOTTED qualname (``Basket.tier``), which no test ever spells as one token: the call
    site is ``Basket().tier(...)`` — a ``Basket`` Name and a ``tier`` Attribute, never a
    ``Basket.tier`` Name. So a bare ``impact.get("Basket.tier")`` always missed, the method's own
    generated test was never associated, and its mutants were then measured against unrelated tests
    and read a misleading ``0/N killed``. Expanding the dotted qualname to its trailing attribute
    (the ``.method`` access every call site carries, regardless of how the receiver is built)
    recovers that test. A plain function name is returned unchanged. Over-inclusion is safe here — an
    extra test file that does not reach the target contributes no kills and none of its lines, so it
    can never manufacture a false ``COMPLETE`` (the same one-directional safety the caller relies on);
    the per-mutant line scoping narrows it back down."""
    if "." not in func_name:
        return (func_name,)
    return (func_name, func_name.rsplit(".", 1)[1])


# ── Layer 3: Full fallback ───────────────────────────────────────


# pytest's DEFAULT `python_files` is BOTH of these, not just `test_*.py`. Discovery matched only the
# first, so a repo whose suite is `*_test.py` (a pytest default) — or a bare `test.py` named via
# `testpaths` — was invisible, and every function in it read a misleading 0% kill rate. Found by
# dogfooding python-slugify: pytest collected its 82-test `test.py`, Wesker's discovery saw zero.
_DEFAULT_TEST_PATTERNS: tuple[str, ...] = ("test_*.py", "*_test.py")


def _is_test_filename(basename: str, patterns: tuple[str, ...]) -> bool:
    """Whether ``basename`` is a pytest test module under ``patterns`` (pure — pinned).

    ``patterns`` are ``python_files`` globs — the repo's configured set, or
    :data:`_DEFAULT_TEST_PATTERNS`. A file matching ANY is a test module, the same OR pytest
    applies. Matches the BASENAME only: ``python_files`` is a filename glob, and matching a full
    path would let a directory component satisfy ``test_*`` and pull non-test files into the suite.
    """
    return any(fnmatch.fnmatch(basename, pat) for pat in patterns)


def _discover_all_test_files(
    project_root: str,
    patterns: tuple[str, ...] = _DEFAULT_TEST_PATTERNS,
    testpaths: tuple[str, ...] = (),
) -> list[str]:
    """Every candidate test file pytest WOULD collect, and no others — the impact map narrows this
    pool by reachability, so a file pytest never collects must not enter it (or one function's
    profile scopes onto a "test" from `bench/` that needs its own deps and errors the collection).

    Mirrors pytest's own rule: WITH ``testpaths``, collect only under those paths (a named file is
    taken as-is — the bare-``test.py`` case a pattern would miss — a dir is pattern-scanned); WITHOUT
    ``testpaths``, recurse the whole tree from the rootdir by ``python_files`` pattern (so a fresh
    install whose tests live at the repo root is still found, not a misleading 0%). A bare
    ``test.py`` matches NEITHER default pattern — pytest collects it only because ``testpaths`` names
    it, and so does this. ``patterns`` / ``testpaths`` come from the caller's resolved regime; the
    defaults keep standalone Wesker correct.
    """
    skip = {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        "build",
        "dist",
        "node_modules",
        ".serena",
        ".lintgate",
    }
    root = Path(project_root)
    found: list[str] = []
    seen: set[str] = set()

    def _add(py: Path) -> None:
        key = str(py)
        if key not in seen:
            seen.add(key)
            found.append(key)

    def _outside_skip(rel: Path) -> bool:
        return not any(part in skip or part.startswith(".") for part in rel.parts[:-1])

    def _scan_dir(base: Path) -> None:
        for py in base.rglob("*.py"):
            try:
                rel = py.resolve().relative_to(root.resolve())
            except (ValueError, OSError):
                continue
            if _outside_skip(rel) and _is_test_filename(py.name, patterns):
                _add(py)

    if testpaths:
        # pytest with `testpaths` collects ONLY under those paths — NOT the whole tree. A `test_*.py`
        # in `bench/`, `examples/`, or `docs/` that pytest never collects must not enter the impact
        # map either, or profiling one function scopes onto a "test" that needs its own deps and
        # errors the collection. Found dogfooding structlog: `bench/test_benchmarks.py` (needs
        # pytest-codspeed) was pulled in for a pure log-level function under `testpaths = "tests"`.
        # Scan WITHIN each testpaths entry — a named FILE is taken as-is (the bare-`test.py` case a
        # pattern would miss), a DIR is pattern-scanned. This is exactly what pytest would collect.
        for tp in testpaths:
            base = Path(tp) if os.path.isabs(tp) else root / tp
            try:
                base.resolve().relative_to(root.resolve())
            except (ValueError, OSError):
                continue
            if base.is_file() and base.suffix == ".py":
                _add(base)
            elif base.is_dir():
                _scan_dir(base)
    else:
        # No `testpaths`: pytest recurses from the rootdir, so scan the whole tree by pattern — the
        # broad candidate pool the impact map then narrows by reachability.
        _scan_dir(root)

    return sorted(found)


def relevant_test_files(
    project_root: str,
    source_file: str,
    func_names: list[str],
    testpaths: tuple[str, ...] = (),
) -> list[str]:
    """Layers 1+2 of :func:`discover_tests` — convention and static impact, WITHOUT the
    full-tree fallback. The test files plausibly exercising ``source_file``, and no others.

    ``discover_tests`` returns every test file in the project: layer 3 appends the
    remainder unconditionally, so its three layers RANK relevance, they do not select on
    it. That is the right contract for a caller that wants the whole suite in a useful
    order, and the wrong one for scoping a single function — profiling one function in this
    repo was handed 49 of 49 test files (549 of 637 callables), and every per-mutant and
    per-trace cost was multiplied by the ~12x of them that cannot reach the target.

    Narrowing can only ever LOSE a covering test — one reached indirectly, through a
    fixture or a dynamic import that no static scan sees. That direction is safe here: a
    missing test can only remove kills and remove covered lines, so the report says MORE
    unpinned behaviour and MORE line gap than the truth. It cannot manufacture a false
    ``COMPLETE``, which is the only error that would matter. The user is asked to pin one
    extra mutant; they are never told a function is specified when it is not.

    EMPTY IS A REAL ANSWER, not a reason to widen. When no test file names this target or
    any function in its file, running the rest of the suite through a full mutant pass
    measures a set that provably does not mention the code under test: every mutant
    survives for the same uninformative reason, and any kill it did report would be
    incidental. The caller's honest move is to synthesize — call sites are harvested from
    the REPO, not from tests, so de-novo generation loses nothing here that the suite
    would have supplied.
    """
    found = _discover_by_convention(project_root, source_file)
    found_set = set(found)
    impact_map = _build_static_impact_map(
        _discover_all_test_files(project_root, testpaths=testpaths)
    )
    for func_name in func_names:
        # A dotted method qualname (`Basket.tier`) is looked up under its trailing attribute too,
        # because the impact map keys on the bare `.tier` a test's call site carries, never the
        # dotted name (issue #25 — methods otherwise associated with no test and read 0/N killed).
        for key in _impact_lookup_keys(func_name):
            for tf in impact_map.get(key, []):
                if tf not in found_set:
                    found.append(tf)
                    found_set.add(tf)
    return found


def route_test_item(
    static_reach: str,
    fixture_reaches: bool,
    caller_reaches: bool,
    observed_reach: str,
    dynamic_uncertain: bool,
) -> str:
    """Route ONE collected item against a target — skip only the provably-impossible (#15, pure — pinned).

    The selector is one-sided by design. Dropping a genuinely relevant test removes kills and
    covered lines, so it OVERSTATES a specification gap; it can never manufacture a kill. So the
    only item skipped is one with POSITIVE evidence it cannot reach the target; everything else
    stays in the pool. The code names BOTH the verdict and its reason, because "ruled out",
    "plausibly reaches", and "could not tell" are different facts a report must keep apart —
    collapsing `unknown` into `impossible` is the exact false-negative this closes (a
    fixture-reached test, dropped, read as `no test reaches this target` → needless synthesis).

    `observed_reach` is the ONLY sound source of impossibility — a prior trace that ran this node
    and recorded the lines it hit:
      * ``reached``     — the node executed the target: candidate, on observation.
      * ``not_reached`` — the node ran and did not touch the target: impossible, on observation.
      * ``unseen``      — no trace has watched this node; a static miss cannot be promoted to
                          impossibility, only widened to unknown.

    `static_reach` is a per-TESTID lattice, NOT a file bit — a sibling test naming the target is no
    evidence THIS item reaches it, so the granularity is the item's own body (#15, per-item — the
    residual that dragged a file's every integration sibling into the eager seed):
      * ``"item"`` — the item's OWN function body statically references the target: a ``candidate_static``
                     seed (the direct-item stratum, the strongest static positive).
      * ``"file"`` — only the item's FILE references the target, not the item itself: a ``file_peer`` —
                     tagged and kept in the pool, NOT a seed candidate. A weak routing reason, so one
                     real test naming the target no longer promotes its file-siblings into the seed.
      * ``"none"`` — the item's file does not reference the target at all.
    ``fixture_reaches`` (a fixture in the item's closure defined in a file that names the target — the
    autouse/conftest reach a body scan cannot see) outranks ``"file"`` but sits below an own-body name.

    ``caller_reaches`` is a positive TRANSITIVE-caller signal (#15 B): the item's body names a
    production function that itself reaches the target, so a test of a public API reaches a private
    helper it never names (``test_resolve_roles`` → ``resolve_roles`` → ``_compute_sets``). It is a
    widen stratum (``caller_reaches``), ranked below a fixture edge and above a ``file_peer`` — first
    among the unknowns (`_unknown_stratum_rank`), never eagerly seeded. Positive-only: it can only
    promote an item toward the front of the widen, never rule one out.

    ``dynamic_uncertain`` tags the item unknown rather than excluding it: plugins or dynamic imports
    mean the static picture is incomplete, and incomplete is not proof of irrelevance.

    THE ROUTER TAGS; THE DRIVER DECIDES WHAT TO TRACE. These codes exist so that decision is explicit
    and disclosable, not so that every unknown is widened. Discovery is an efficiency device for
    finding the tests applicable to ONE function, never a proof of a negative over the suite: a test
    with no static path to the target cannot be discovered by tracing it, only found to not reach at
    the price of running it. Detective (2026-09-05) widens the ``caller_reaches`` stratum only and
    discloses ``file_peer`` / ``unknown_dynamic`` / ``unknown_no_path`` as "not consulted" — a
    sibling's name is no evidence about this item — with no opt-in; a missed dynamic reacher
    under-counts the FLOOR (one redundant generated test), never the ceiling. The widen's gap
    (`next_routing_action`) is therefore sound relative to the driver's APPLICABLE set.
    """
    if observed_reach == "reached":
        return "candidate_observed"
    if observed_reach == "not_reached":
        return "impossible_observed"
    if static_reach == "item":
        return "candidate_static"
    if fixture_reaches:
        return "candidate_fixture"
    if caller_reaches:
        return "caller_reaches"
    if static_reach == "file":
        return "file_peer"
    if dynamic_uncertain:
        return "unknown_dynamic"
    return "unknown_no_path"


def route_admits(code: str, conservative: bool) -> bool:
    """Whether a routed item stays in the candidate pool (#15, pure — pinned).

    Default (sound, one-sided): everything but a provably-impossible item stays — `unknown` is
    KEPT, because a static miss is not proof of irrelevance. `conservative` is the opt-in
    fast/lossy mode: it narrows to CANDIDATES only, dropping `unknown`, trading the one-sided
    guarantee for speed. A gap produced under `conservative` is a conservative shortlist result
    and must be labelled so by the caller, never rendered as a proof of specification.
    """
    if code.startswith("impossible"):
        return False
    if conservative:
        return code.startswith("candidate")
    return True


def callable_fixture_origins(call: Any) -> tuple[str, ...]:
    """The files where a live item's fixtures are DEFINED, or () (#15).

    Stamped at build time by ``pytest_runner._make_item_callable`` from the item's
    ``_fixtureinfo``. Empty for the legacy/re-collected backends and for any item whose closure
    could not be read — all of which route to ``unknown`` (kept), never to a false ``impossible``.
    Read through this accessor, not a raw attribute, so a backend that carries the closure
    differently has one seam to change."""
    got = getattr(call, "__wesker_fixture_origins__", ())
    return tuple(got) if got else ()


def _fixture_files_reaching_target(live: list[Any], func_names: list[str]) -> set[str]:
    """Fixture-definition files whose source statically references the target (#15, fixture edge).

    A fixture file — a conftest, a plugin, the test module itself — that imports the target's
    module or names a target function is a positive reach for every item whose closure includes it:
    the autouse/conftest path a test-body name scan cannot see. Built from the union of
    fixture-origin files across the live suite and scanned with the same static-impact map the
    test-file selector uses, so a fixture that calls ``target(...)`` is caught by the same key."""
    files = {os.path.realpath(f) for c in live for f in callable_fixture_origins(c)}
    if not files:
        return set()
    impact = _build_static_impact_map(sorted(files))
    reaching: set[str] = set()
    for func_name in func_names:
        for key in _impact_lookup_keys(func_name):
            for tf in impact.get(key, []):
                reaching.add(os.path.realpath(tf))
    return reaching


def _route_live_callables(
    live: list[Any], scoped: list[str], func_names: list[str], conservative: bool
) -> list[Any]:
    """Filter the live suite by routing each item (#15) — keep all but the provably-impossible.

    Without an observed trace nothing is impossible, so the DEFAULT keeps the whole live suite:
    a static miss is not proof of irrelevance, and dropping a fixture-reached test was the exact
    false gap this closes. The value the routing adds is that ``conservative`` can now narrow to
    static/fixture candidates WITHOUT dropping a fixture-reached test, and every kept/dropped
    decision carries a reason. Observed-trace impossibility (the sound narrowing that makes
    successive passes cheap) is the follow-up owned with the trace evidence (#20/#17)."""
    keep_files = {os.path.realpath(p) for p in scoped}
    fixture_ref = _fixture_files_reaching_target(live, func_names)
    kept: list[Any] = []
    for c in live:
        names_target = os.path.realpath(callable_origin(c) or "") in keep_files
        fx = {os.path.realpath(f) for f in callable_fixture_origins(c)}
        fixture_reaches = bool(fx & fixture_ref)
        # The default keep-all router routes at FILE scope (`in keep_files`) and carries `func_names`
        # — a whole module's targets, not one — so there is no single target to attribute a per-item
        # body reference to, and its `unknown` is KEPT regardless. Preserve that exactly by mapping
        # the in-scope bit onto the static lattice; the per-item precision (#15) belongs to the SEED
        # router `partition_live_callables`, where a file-peer was wrongly entering the seed.
        static_reach = "item" if names_target else "none"
        # The default keep-all router has no single target for a per-item caller slice — pass False.
        code = route_test_item(static_reach, fixture_reaches, False, "unseen", False)
        if route_admits(code, conservative):
            kept.append(c)
    return kept


def _files_referencing_target(files: list[str], target_name: str) -> set[str]:
    """Realpaths of the ``files`` whose AST statically references ``target_name`` (the target's
    simple name).

    This is what makes a SEED a strict subset: ``_route_live_callables`` keeps every reachable-file
    test as a candidate because it routes at FILE granularity, but a test whose file names the target
    is far likelier to enter it than one that merely imports the module. An unparseable file is
    treated as referencing (a candidate): we never rule a test OUT on a parse failure, matching the
    one-sided soundness of ``route_test_item`` (only observed evidence proves impossibility)."""
    out: set[str] = set()
    for p in files:
        try:
            with open(p, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=p)
        except (OSError, SyntaxError, ValueError):
            out.add(os.path.realpath(p))
            continue
        for n in ast.walk(tree):
            if (isinstance(n, ast.Name) and n.id == target_name) or (
                isinstance(n, ast.Attribute) and n.attr == target_name
            ):
                out.add(os.path.realpath(p))
                break
    return out


def _item_body_names(call: Any) -> frozenset[str]:
    """The simple names the item's OWN function body statically references (#15, per-item).

    Read through :func:`callable_source` — the contract accessor for the user's underlying test — so
    live, recollected, and legacy backends resolve to the real test function, never Wesker's wrapper
    body (identical for every item, which would make every test look like it names the target).
    Collects bare-``Name`` ids AND ``Attribute`` attrs (so ``obj.target`` names ``target``), the same
    two-form match ``_files_referencing_target`` uses. This is the per-TESTID signal a FILE scan
    cannot give: a sibling test in the same file naming the target does not put that name in THIS
    item's set (residual-1). One parse serves both axes — the static-reach axis (``target_name`` in
    the set) and the transitive-caller axis (#15 B, a caller name in the set). One-sided and
    best-effort: any failure to read or parse the source returns the EMPTY set, degrading the item to
    a file/unknown stratum (kept, widened), never a false drop.
    """
    fn = callable_source(call)
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        return frozenset()
    try:
        tree = ast.parse(textwrap.dedent(src))
    except (SyntaxError, ValueError):
        return frozenset()
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            names.add(n.id)
        elif isinstance(n, ast.Attribute):
            names.add(n.attr)
    return frozenset(names)


def _unknown_stratum_rank(code: str) -> int:
    """Order the widen (unknown) stratum most-likely-reacher first (#15 C/B), so an item-incremental
    widen discharges its obligations before paying for the weaker signals. ``caller_reaches`` (the
    item names a production caller that reaches the target — #15 B) is the strongest widen signal,
    then ``file_peer`` (its FILE names the target), then ``unknown_dynamic`` (a plugin / dynamic
    import MIGHT reach it), then ``unknown_no_path`` (no static signal at all). An unrecognised code
    sorts last. The order is over whatever the driver hands the widen; which strata it hands over is
    the driver's policy (Detective: ``caller_reaches`` only — see `route_test_item`)."""
    return {
        "caller_reaches": 0,
        "file_peer": 1,
        "unknown_dynamic": 2,
        "unknown_no_path": 3,
    }.get(code, 4)


def partition_live_callables(
    live: list[Any],
    scoped: list[str],
    target_name: str,
    func_names: list[str],
    observed_reach: dict[str, str] | None = None,
    caller_names: set[str] | None = None,
) -> tuple[list[Any], list[tuple[Any, str]], list[Any]]:
    """Partition into candidate / TAGGED-unknown / proof-grade impossible for ONE function (#15).

    Each unknown is returned as ``(callable, route_code)`` (#D3, §8.3): the widen stratum's code —
    ``caller_reaches`` / ``file_peer`` / ``unknown_dynamic`` / ``unknown_no_path`` — travels WITH its
    item, so the driver reads a caller-reacher off the tag instead of RE-PARSING every unknown's body
    (`_item_body_names`) a second time to recover a bit computed here and discarded — and so the
    driver can DECIDE which strata to widen and disclose the rest (Detective widens ``caller_reaches``
    only; see `route_test_item`). Candidates and impossibles stay plain callable lists — the seed is
    traced whole and the impossibles are dropped, so neither consumes a code.

    Static and fixture evidence can only promote an unseen item to CANDIDATE. The third bucket is
    populated solely from an exact per-TestId observation loaded under the same target content,
    test/fixture context, and pytest regime. Missing evidence remains UNKNOWN. ``caller_names`` are
    production functions that reach the target (#15 B, a one-hop backward slice): an item naming one
    is a ``caller_reaches`` widen stratum — it reaches the target though it never names it. The legacy
    :func:`split_live_callables` wrapper preserves its two-way API for callers without observations.
    """
    naming_files = _files_referencing_target(scoped, target_name)
    fixture_ref = _fixture_files_reaching_target(live, func_names)
    _caller_names = frozenset(caller_names or ())
    candidates: list[Any] = []
    _unknown_rows: list[tuple[str, Any]] = []
    impossible: list[Any] = []
    observed_reach = observed_reach or {}
    for c in live:
        origin = os.path.realpath(callable_origin(c) or "")
        # Per-TESTID (#15): the item's OWN body naming the target is a `candidate_static` seed; only
        # its FILE naming it (a sibling test does, not this item) is a `file_peer` — kept, widened,
        # never seeded. `_caller_names` are production functions that reach the target (#15 B): an
        # item naming one reaches the target though it never names it (a `caller_reaches` widen
        # stratum). One body parse serves both axes; falls back to the file bit / no caller signal
        # when the body cannot be read (one-sided, kept).
        body_names = _item_body_names(c)
        if target_name in body_names:
            static_reach = "item"
        elif origin in naming_files:
            static_reach = "file"
        else:
            static_reach = "none"
        caller_reaches = bool(_caller_names & body_names)
        fx = {os.path.realpath(f) for f in callable_fixture_origins(c)}
        fixture_reaches = bool(fx & fixture_ref)
        code = route_test_item(
            static_reach,
            fixture_reaches,
            caller_reaches,
            observed_reach.get(callable_test_id(c), "unseen"),
            False,
        )
        if code.startswith("candidate"):
            candidates.append(c)
        elif code.startswith("impossible"):
            impossible.append(c)
        else:
            _unknown_rows.append((code, c))
    # Order the widen (unknown) stratum most-likely-reacher first (#15 C), so the item-incremental
    # widen discharges its obligations before tracing the weaker signals. Stable — discovery order is
    # kept within a rank; `candidates`/`impossible` keep discovery order (the seed is traced whole).
    unknowns = [
        (c, code)
        for code, c in sorted(_unknown_rows, key=lambda r: _unknown_stratum_rank(r[0]))
    ]
    return candidates, unknowns, impossible


# ── Test callable loading ────────────────────────────────────────


def _parametrize_cases(func: Any) -> list[Any] | None:
    """Expand a ``@pytest.mark.parametrize``-decorated test into one bound, runnable callable per
    case — the legacy loader's parity with pytest for the parametrize forms it can resolve without a
    live session.

    The decorator only ATTACHES marks; it leaves the function's ORIGINAL signature intact, so appending
    the bare object yields an uncallable ``test(args, expected)`` that raises ``TypeError`` the moment
    the profiler calls it — and that raise reads as a crash, silently dropping the case's value-kills and
    line coverage (a parametrized golden then profiles as one case, so a re-profile disagrees with the
    live-pytest pass). Stacked marks take the cartesian product (pytest's own rule); ``pytest.param(...)``
    values are unwrapped. Returns None when there is no parametrize mark, or when a form cannot be
    resolved here (unrecognized shape, fixtures, indirect) — the caller then keeps its prior behavior for
    that callable, so this only ever ADDS coverage, never removes a case that used to load.
    """
    marks = [
        m
        for m in getattr(func, "pytestmark", ())
        if getattr(m, "name", "") == "parametrize"
    ]
    if not marks:
        return None

    def _is_paramset(v: Any) -> bool:
        # A pytest.param(...) ParameterSet — namedtuple(values, marks, id). Checking all three fields
        # (not just `.values`) avoids mis-reading a dict/namedtuple VALUE as a wrapper to unwrap.
        return hasattr(v, "values") and hasattr(v, "marks") and hasattr(v, "id")

    try:
        combined: list[dict] = [{}]
        for m in marks:
            argnames, argvalues = m.args[0], m.args[1]
            names = (
                [s.strip() for s in argnames.split(",")]
                if isinstance(argnames, str)
                else list(argnames)
            )
            frags: list[dict] = []
            for v in argvalues:
                if _is_paramset(v):
                    vals: tuple = tuple(v.values)
                elif len(names) == 1:
                    vals = (
                        v,
                    )  # a single argname takes each value whole (even a tuple is ONE value)
                else:
                    vals = tuple(v)
                frags.append(dict(zip(names, vals, strict=False)))
            combined = [{**c, **f} for c in combined for f in frags]
    # BLE001: parametrize marks carry arbitrary user objects; one that cannot be
    # expanded falls back to the bare callable (the caller's `None` branch)
    except Exception:  # noqa: BLE001
        return None

    cases: list[Any] = []
    for i, kwargs in enumerate(combined):

        def _case(_kwargs=kwargs, _i=i):
            return func(**_kwargs)

        # Mirror the live-item convention: siblings SHARE __name__ (the union key in trace_suite) and
        # differ on __qualname__ (the per-case discriminator test_fingerprint folds in), so the legacy
        # and pytest paths attribute a parametrized case's coverage identically.
        _case.__name__ = func.__name__
        _case.__qualname__ = f"{getattr(func, '__qualname__', func.__name__)}[{i}]"
        _case.__doc__ = func.__doc__
        cases.append(_case)
    return cases


def load_test_callables(
    test_files: list[str], project_root: str | None = None
) -> list[Any]:
    """Load all test_* callables from test files, including class methods.

    Intra-project imports in a test (``from calc import add``) resolve only if the code's
    directory is importable, so the project root and each test file's own directory are
    put on ``sys.path`` before import — the rootdir insertion pytest does for you, which
    the legacy loader must do itself (else a fresh no-pytest user gets import errors and a
    misleading 0% kill rate)."""
    callables: list[Any] = []
    for path in filter(
        None, [project_root, *(str(Path(tf).parent) for tf in test_files)]
    ):
        ap = os.path.abspath(path)
        if ap not in sys.path:
            sys.path.insert(0, ap)
    for tf in test_files:
        # Key the module cache on file CONTENT, not just its stem. A long-lived
        # process (or a converge loop) rewrites generated test files in place; a
        # stem-only cache would serve the stale prior version via sys.modules,
        # hiding freshly written killing tests as false survivors.
        try:
            with open(tf, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()[:16]
        except OSError:
            continue
        stem_prefix = f"_wesker_test_{Path(tf).stem}_"
        mod_name = f"{stem_prefix}{digest}"
        if mod_name in sys.modules:
            # Same content already loaded — reuse.
            mod = sys.modules[mod_name]
        else:
            # Evict any prior-content module for this file so sys.modules can't grow
            # without bound across rewrites.
            for stale in [m for m in list(sys.modules) if m.startswith(stem_prefix)]:
                sys.modules.pop(stale, None)
            try:
                spec = importlib.util.spec_from_file_location(mod_name, tf)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
            # BLE001/S112: importing a test module runs arbitrary user code; a module
            # that cannot be imported contributes no callables to this fallback loader
            except Exception:  # noqa: BLE001, S112
                continue

        for name in dir(mod):
            obj = getattr(mod, name)
            if name.startswith("test_") and callable(obj):
                # A @parametrize'd function is uncallable bare (its params are still required); expand
                # it into one bound callable per case so the fallback matches the pytest backend.
                cases = _parametrize_cases(obj)
                callables.extend(cases if cases is not None else [obj])
            elif isinstance(obj, type) and (
                (issubclass(obj, unittest.TestCase) and obj is not unittest.TestCase)
                or name.startswith("Test")
            ):
                # unittest.TestCase subclasses use any naming (e.g. the common
                # `<Name>Tests` suffix); detect by type, not name prefix. Bind
                # the method name so TestCase instantiation succeeds.
                for mname in dir(obj):
                    if mname.startswith("test_"):
                        try:
                            callables.append(getattr(obj(mname), mname))
                        # BLE001: instantiating a user TestCase runs its __init__; try
                        # the no-argument form before giving up on the method
                        except Exception:  # noqa: BLE001
                            try:
                                callables.append(getattr(obj(), mname))
                            # BLE001/S110: neither form constructs; the method is skipped
                            except Exception:  # noqa: BLE001, S110
                                pass
    return callables


# The suite of a LIVE pytest session, when one is active (see `profile_codebase_live`).
# Threaded as ambient context rather than a parameter because the live-session runner
# INVERTS CONTROL: pytest calls us from inside `pytest_runtestloop`, so the callables
# cannot be passed down through profile_codebase -> profile_file -> discover_*
# without changing every signature Detective imports. Unset by default, so every
# existing caller — Detective included — takes the ordinary discovery path unchanged.
# `None` is already a MEANINGFUL budget — "unbounded, the historical pass" — so it cannot double as
# "caller said nothing". A sentinel keeps the three states distinct: unset (use the engine's
# default), None (explicitly unbounded), a number (that budget). Without it, a consumer that simply
# does not mention budgets would be indistinguishable from one asking for an unbounded trace, and
# the engine's defaults — the only thing making the baseline phase finite — would silently vanish
# for every caller of this seam.
_UNSET: Any = object()

_LIVE_SUITE: ContextVar[list[Any] | None] = ContextVar(
    "wesker_live_suite", default=None
)

# The root that `callable_test_id` relativizes a legacy origin against (issue #16).
#
# A ContextVar rather than a parameter because the SAME test must produce the SAME id at
# every site or the suite-wide maps stop intersecting. Coverage is keyed in `trace_suite`,
# which has a project root to hand; the kill vocabulary is keyed inside `evaluate_mutant`,
# which is per-mutant, hot, and several frames from any caller that knows the root.
# Threading a parameter down that path makes agreement a discipline every future call site
# has to remember — and the failure is silent: relative-vs-absolute ids simply intersect to
# nothing, reporting every mutant a covered test kills as an unpinned survivor. Read from
# one place, the two vocabularies cannot disagree by construction. Same reason `_LIVE_SUITE`
# and `_SESSION_BASELINE` are session state rather than arguments.
_PROJECT_ROOT: ContextVar[str | None] = ContextVar("wesker_project_root", default=None)


DISCOVERED_CALLABLE_CONTRACT = """What every discovered test callable guarantees — THE single reference (issue #6).

Three backends hand out callables, in three shapes:

* live pytest items — ``pytest_runner._make_item_callable`` wrappers,
* re-collected pytest — ``pytest_discovery`` closures (parametrized bindings, TestCase runners),
* the legacy loader — plain function objects.

Which shape a consumer receives depends on in-process session state, so NO consumer may
branch on the shape. The contract every shape satisfies:

``__name__``
    The test's display/matrix name. A bracketed suffix (``test_x[case0]``) is a
    parametrized ROW of one live test, never a function of its own. NOT unique across
    files — never an identity on its own.
``__qualname__``
    The pytest nodeid when one exists (path::name[case]), else the name. The most
    discriminating identity string a callable carries.
``__wesker_origin__`` (optional, stamped at build time)
    Absolute path of the test FILE the callable stands for. The only truth for closures
    whose code object lives in Wesker's own modules. Read it through
    :func:`callable_origin`, never directly.
``__wrapped__`` (optional)
    The USER's underlying test function. ``inspect.getsource``/``unwrap`` follow it, and
    content-hashing consumers (trace cache, Detective's verdict cache) depend on it. Read
    it through :func:`callable_source`, never directly.
``__wesker_item_status__`` (optional, live pytest items only)
    pytest's terminal category for the callable's LAST run (#17): a skip and an expected
    failure return normally, so this is the only place they differ from a pass. Read it
    through :func:`callable_item_status`, never directly.
Invocation
    Zero-argument call, raising on test failure. Parametrized bindings are already bound.

Consumers resolve identity ONLY through the accessors below — a raw ``__code__`` /
``__wrapped__`` / ``__name__`` read is correct under one backend and silently wrong under
another (Detective's ``_locate`` bug: right under the legacy loader, a no-op under the
pytest backend, invisible to 312 green tests). Old call sites migrate as they are touched;
new ones start here.
"""


def callable_origin(call: Any) -> str | None:
    """Absolute path of the test FILE a discovered callable came from, or None.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the ORIGIN axis. A
    ``__wesker_origin__`` tag outranks everything (stamped at build time, and
    the only truth for closures whose code object lives in Wesker's own modules);
    ``__wrapped__`` is the live-item wrapper's pointer to the real test function;
    the raw ``__code__.co_filename`` is the plain-function fallback. Consumers
    that need "which file defines this test" (Detective's ``suite_edit._locate``)
    MUST resolve through this — reading ``__code__`` directly attributes every
    wrapper to ``pytest_runner.py``/``pytest_discovery.py``.
    """
    tagged = getattr(call, "__wesker_origin__", None)
    if tagged:
        return str(tagged)
    real = getattr(call, "__wrapped__", call)
    code = getattr(real, "__code__", None)
    f = getattr(code, "co_filename", None)
    return os.path.abspath(f) if f else None


def callable_source(call: Any) -> Any:
    """The USER's underlying test function for a discovered callable — itself when it is
    already the plain function.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the SOURCE axis. Wrapper shapes
    carry the real test as ``__wrapped__`` so introspection (``inspect.getsource``,
    content fingerprints) reads the user's code instead of Wesker's wrapper body, which is
    identical for every test in the suite and collapses any source-keyed cache to one
    entry. New consumers reach the source function through this, never through a raw
    ``__wrapped__`` read.
    """
    return getattr(call, "__wrapped__", call)


def callable_item_status(call: Any) -> str:
    """pytest's terminal category for the LAST run of a live-item callable, or ``unobserved``.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the STATUS axis (#17). The live-session
    wrapper returns normally for a pass, a skip and an expected failure alike, so the category rides
    beside the return on ``__wesker_item_status__`` (``pytest_runner._make_item_callable``). Read it
    right after the run it describes: the next run overwrites it. Any other callable shape — a plain
    function, a legacy closure — carries none and reads ``unobserved``, which leaves the engine's own
    run code to decide (``trace_evidence.baseline_outcome``).

    ``marked`` (#17) is the one exception: a callable with no live status that carries pytest
    ``skip`` / ``skipif`` / ``xfail`` marks. The route that produced it does not evaluate marks, so
    running it says nothing about what pytest would have made of it, and the baseline types it
    ``untyped`` rather than reading a clean return as a pass or a raise as a wrong expectation.
    """
    value = getattr(getattr(call, "__wesker_item_status__", None), "value", None)
    if isinstance(value, str):
        return value
    marks = getattr(call, "pytestmark", None)
    names = (
        {getattr(m, "name", None) for m in marks} if isinstance(marks, list) else set()
    )
    if names & {"skip", "skipif", "xfail"}:
        return "marked"
    return "unobserved"


def callable_base_name(call: Any) -> str:
    """The test's FUNCTION name with any parametrize row id stripped —
    ``test_x[case0]`` → ``test_x``.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the NAME axis. A bracketed
    ``__name__`` is a ROW of one live test, never a function of its own; consumers
    grouping rows to their test (row pruning, ownership matching) resolve through
    this instead of re-implementing the split.
    """
    name = str(getattr(call, "__name__", "") or "")
    return name.split("[", 1)[0]


def callable_case_id(call: Any) -> str:
    """The parametrize row id, or ``""`` for a non-parametrized test —
    ``test_x[case0]`` → ``case0``.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the CASE axis, the complement
    of :func:`callable_base_name`. The principal backend shape puts the discriminator
    in the NODEID, not the display name: live and legacy wrappers deliberately share a
    base ``__name__`` and carry ``test_golden[args0]`` on ``__qualname__``. A
    bracketed ``__name__`` wins when present (the recollected-closure shape); else the
    nodeid's FINAL bracket suffix is the row id — final, because a nodeid can carry
    brackets in its path components too.
    """
    name = str(getattr(call, "__name__", "") or "")
    if "[" in name and name.endswith("]"):
        return name.split("[", 1)[1][:-1]
    node_id = callable_node_id(call)
    if node_id.endswith("]") and "[" in node_id:
        return node_id.rsplit("[", 1)[1][:-1]
    return ""


def callable_node_id(call: Any) -> str:
    """The most discriminating identity string a discovered callable carries: the
    pytest nodeid when one exists (stamped on ``__qualname__`` at build time), else
    the display name.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the IDENTITY axis. This is
    what per-case caches key on (``trace_cache.test_fingerprint``): sibling
    parametrized cases share their function's SOURCE, and only the nodeid tells them
    apart.
    """
    return str(getattr(call, "__qualname__", "") or getattr(call, "__name__", "") or "")


def resolve_test_id(
    node_id: str,
    display_name: str,
    origin: str,
    project_root: str | None,
    case: str,
) -> str:
    """The pure DECISION behind :func:`callable_test_id`: five observed facts about a
    test in, one suite-wide identity string out.

    Split from the accessor so the decision is PINNABLE. ``callable_test_id`` takes an
    arbitrary object, and Detective's ``--input`` parses a literal allowlist on purpose
    (no arbitrary code execution), so a callable argument cannot be expressed and three
    branches here were unreachable by input synthesis. Taking only ``str``/``None`` moves
    the whole contract inside the literal grammar; the accessor above keeps the object
    handling and holds no decision of its own. Same split as the exit-contract extraction
    in Detective #50 — the reason this repo can claim a mutation-complete pin at all.

    ``::`` means the collection produced a real pytest nodeid, which is already unique and
    root-relative, so it is returned untouched. Otherwise the id is synthesized and
    namespaced ``legacy:`` so the two can never be confused for one another.

    THE ``#`` SUFFIX IS A CORRECTNESS FLOOR, NOT DECORATION. The replacement id must never
    merge two tests the old ``__name__`` key kept apart, or #16 regresses the very property
    it exists to establish. ``__qualname__`` is normally the more discriminating of the two,
    but not always: closures minted by a factory all share ``factory.<locals>.inner`` while
    carrying distinct ``__name__``s. Caught by ``test_session_budget_names_the_tests_it_never_reached``,
    where ``heavy_1`` and ``heavy_2`` collapsed onto one entry and a 2-test cut reported as 1.
    So when ``display_name`` is not the final dotted segment of the qualname the two carry
    INDEPENDENT information, and both are kept. For an ordinary function they agree and the
    id stays clean.

    ``origin`` is relativized only when a root is supplied; a ``ValueError`` (a Windows
    cross-drive path) leaves the absolute origin standing rather than failing the run —
    still unique, merely not portable, and visibly so in the returned string.
    """
    if "::" in node_id:
        return node_id
    if origin and project_root:
        with contextlib.suppress(ValueError):
            origin = os.path.relpath(origin, project_root)
    base = node_id.split("[", 1)[0] or display_name or "unknown"
    if display_name and display_name != base.rsplit(".", 1)[-1]:
        base = f"{base}#{display_name}"
    return f"legacy:{origin or '?'}::{base}{f'[{case}]' if case else ''}"


def callable_test_id(call: Any, project_root: str | None = None) -> str:
    """The SUITE-WIDE identity of a discovered test: its pytest nodeid when the
    collection produced one, else an explicitly namespaced ``legacy:`` fallback that
    can never be mistaken for a nodeid.

    Accessor of :data:`DISCOVERED_CALLABLE_CONTRACT` — the axis every suite-wide map
    keys on (issue #16). :func:`callable_node_id` is the RAW accessor and is not
    sufficient as a key: it degrades silently to a display ``__name__``, so a legacy row
    and a real nodeid become indistinguishable strings and two different tests can
    collide on one entry. Maps keyed here can always name WHICH pytest item supplied an
    observation, which is the whole content of #16; ``__name__`` keying could not, and
    unioned the collision instead (see :meth:`SessionBaseline.replaced`).

    NAMED ``callable_test_id``, not ``test_id``: pytest collects ``test_*`` from any module
    it imports, so the shorter name would be collected as a test the moment a test module
    imported it — erroring on unfillable ``call``/``project_root`` fixtures. It also joins the
    accessor family (:func:`callable_node_id`, :func:`callable_origin`,
    :func:`callable_base_name`, :func:`callable_case_id`) that this contract already uses.

    This function READS; :func:`resolve_test_id` DECIDES. Every branch lives there so it can
    be pinned against a literal grammar — see that docstring for why the split exists.

    ``project_root`` defaults to :data:`_PROJECT_ROOT`, the session's root, so that a caller
    deep in the mutant loop yields the same id as the baseline tracer without threading an
    argument between them. Pass it explicitly only to compute an id OUTSIDE a session.
    """
    root = project_root if project_root is not None else _PROJECT_ROOT.get()
    return resolve_test_id(
        callable_node_id(call),
        str(getattr(call, "__name__", "") or ""),
        callable_origin(call) or "",
        root,
        callable_case_id(call),
    )


def discover_test_callables(
    project_root: str,
    source_file: str,
    func_names: list[str],
    backend: str = "auto",
    extra_dirs: list[str] | None = None,
    conservative: bool = False,
    testpaths: tuple[str, ...] = (),
) -> list[Any]:
    """Discover runnable test callables — a dial over two backends.

      * ``"pytest"`` — pytest's own collection (robust across every convention:
        TestCase suffixes, mixins, parametrization, conftest);
      * ``"legacy"`` — Wesker's original hand-rolled loader
        (``discover_tests`` + ``load_test_callables``);
      * ``"auto"``   — try pytest, fall back to legacy (the default).

    pytest is the preferred/main path; the legacy loader stays intact as the
    fallback, so projects without pytest — or that pytest cannot collect —
    behave exactly as before.

    ``extra_dirs`` are additional roots to collect from, beyond ``project_root``
    — used when a caller wrote tests OUTSIDE the project tree (e.g. converge's
    ``--write-dir`` pointing at a scratch dir) and the kill count must still
    reflect them. Without this, tests written out-of-tree are invisible to
    discovery and the run reports a misleading 0% — the opposite of honest.
    """
    # Only EXISTING extra roots: a caller (converge) may pass its write-dir before
    # it has written anything there (the first profiling pass runs BEFORE tests are
    # written). Passing a nonexistent path to pytest's collector aborts collection
    # entirely → silent fallback to the legacy loader → a DIFFERENT test set and
    # inconsistent survivor counts. Filtering by existence is correct by lifecycle:
    # skip the empty/not-yet-created dir early, include it once tests land there.
    # A live pytest session outranks every backend: its items carry real fixtures,
    # conftest and lifecycle, which no re-collection here can reproduce. The session
    # already collected the whole suite, so the same list serves every file — for as long
    # as the suite is what it was when the session opened. A consumer that WRITES tests
    # must say so via `refresh_live_suite`; see there for what went wrong when it could not.
    full_path = (
        os.path.join(project_root, source_file)
        if not os.path.isabs(source_file)
        else source_file
    )
    extra = [os.path.abspath(d) for d in (extra_dirs or []) if os.path.isdir(d)]

    # A live session collected the whole suite once, WITH real fixtures/conftest/lifecycle —
    # route over what it already holds. This runs BEFORE the empty-`scoped` early return below,
    # and that ordering is the fix (#15): an empty static shortlist is NOT "no test reaches this
    # target" when the live suite may reach it through a fixture edge the name scan cannot see.
    # The default keeps every item that is not provably impossible (unknown stays in the pool), so
    # a fixture-reached test is no longer dropped as a false gap; `conservative` narrows to
    # static/fixture candidates. Origin/closure resolve through the contract accessors, and
    # comparisons are `realpath` — a live origin is pytest-canonicalised while `scoped` carries the
    # caller's spelling, so on any symlinked root the two must be normalised or the filter silently
    # empties the suite.
    live = _LIVE_SUITE.get()
    # PROVEN-IDENTITY SHORT-CIRCUIT (exhaustive [R-exec] probe, #15 C2). At the default
    # `conservative=False`, `_route_live_callables` admits EVERY per-item route it can produce —
    # static_reach×fixture over {item,none}×{T,F}, with caller/observed/dynamic fixed as it passes
    # them, yields only candidate_static / candidate_fixture / unknown_no_path, all kept — so its
    # result is exactly `live`. Return it WITHOUT computing the impact map: `relevant_test_files`
    # was built on every live profiling call and then discarded by that identity (the "computed
    # every live call, discarded" waste, §4.5). The `conservative=True` narrowing (which DOES drop
    # `unknown_no_path`) still runs the router below, where `scoped` is the file bound it needs.
    if live is not None and not conservative:
        return live

    # SCOPE FIRST for every path that actually consumes it — the non-live backends below and the
    # conservative live router. Profiling ONE function was previously handed every test file, and
    # each backend then paid for the ~12x that cannot reach the target: collection, baseline, and
    # again per mutant.
    scoped = relevant_test_files(
        project_root, full_path, func_names, testpaths=testpaths
    )
    if live is not None:
        return _route_live_callables(live, scoped, func_names, conservative)

    # Non-live: no already-collected suite to keep, and nothing statically reaches the target with
    # no out-of-tree root named — return empty rather than run every unrelated test through a full
    # mutant pass to relearn what `scoped` already said. The caller reads [] as "synthesize".
    if not scoped and not extra:
        return []

    if backend in ("auto", "pytest"):
        try:
            from Wesker.pytest_discovery import collect_pytest_callables

            # Hand pytest the scoped FILES, not the tree: it then collects only those,
            # so the narrowing is paid back in collection time too, not just afterwards.
            # The extra roots are absolute so they collect regardless of cwd, and never
            # overlap the in-tree paths.
            #
            # #15 IS REAL AND IS NOT FIXED HERE. Explicit arguments are not the repo's ordinary
            # invocation: they bypass the `testpaths`/recursion route and can load a different
            # conftest/plugin surface. But the two routes were MEASURED against each other while
            # attempting the swap, and they differ in IMPORT BEHAVIOUR, not merely in conftest
            # surface — collecting from the root drops a test whose module-level
            # `from <target> import ...` cannot resolve, because `sys.path` is seeded
            # differently. Switching naively therefore LOSES exactly the tests that reach the
            # target and reports "nothing reaches this" — the false-negative direction, which is
            # worse than the defect. Doing this properly needs the runner-derived import
            # identity and effective import mode that Detective #58 specifies; it is not a
            # matter of which paths are passed.
            collected = collect_pytest_callables(
                project_root, paths=list(scoped) + extra
            )
        # BLE001: collection runs the target's conftests and plugins; any failure
        # falls through to the legacy loader below (unless the backend is pytest)
        except Exception:  # noqa: BLE001
            collected = None
        if collected:
            return collected
        if backend == "pytest":
            return []
    # Legacy fallback: hand-rolled discovery + loader. Union the scoped project-tree test
    # files with any found under the extra roots so out-of-tree tests still load.
    files = list(scoped)
    seen = set(files)
    for d in extra:
        for tf in _discover_all_test_files(d):
            if tf not in seen:
                files.append(tf)
                seen.add(tf)
    return load_test_callables(files, project_root)


# ── AST utilities ────────────────────────────────────────────────


def resolve_original_func(full_path: str, qualname: str) -> Any:
    """The LIVE function object for ``(source file, qualname)``, or None.

    Test-impact scoping needs the original callable: its ``__code__.co_filename`` is
    the authoritative identity the tracer attributes coverage to. The discovered tests
    have already imported the module under test (that is how they call it), so the
    live object is reachable from ``sys.modules`` — matched by FILE rather than by a
    guessed dotted name, which stays correct under src-layouts, namespace packages and
    same-named siblings. Walks the qualname so ``Class.method`` resolves too.

    Returns None when the module was never imported or the attribute path does not
    resolve; the caller then simply does not scope (full test set — always sound).
    """
    target = os.path.abspath(full_path)
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        try:
            if os.path.abspath(f) != target:
                continue
        except (OSError, ValueError):  # pragma: no cover — exotic __file__
            continue
        obj: Any = mod
        for part in qualname.split("."):
            obj = getattr(obj, part, None)
            if obj is None:
                break
        if obj is not None and callable(obj):
            return obj
    return None


def walk_functions(
    tree: ast.Module,
) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Walk AST yielding (qualname, node) for each function."""
    results: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []

    def _walk(scope: ast.AST, prefix: str) -> None:
        for node in getattr(scope, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{node.name}" if prefix else node.name
                results.append((name, node))
            elif isinstance(node, ast.ClassDef):
                cp = f"{prefix}{node.name}." if prefix else f"{node.name}."
                _walk(node, cp)

    _walk(tree, "")
    return results


# ── Cached state for Layer 2 predictive priors ─────────────────


def _load_cached_state(project_root: str) -> dict | None:
    """Load cached mutation report from a previous Wesker run.

    Reads ``.wesker/mutation_report.json`` which contains per-category
    aggregate survival data. Returns the full report dict (with a
    ``per_category`` list), or None if no cache exists.

    This enables Layer 2 (§6.2): historical survival rates inform which
    categories are most likely to contain specification gaps, so budget
    is spent where information gain is highest.
    """
    report_path = Path(project_root) / ".wesker" / "mutation_report.json"
    if not report_path.exists():
        return None
    try:
        return json.loads(report_path.read_text())
    except (OSError, ValueError):
        # An unreadable or corrupt cache is the same as no cache. ValueError covers both
        # json.JSONDecodeError and UnicodeDecodeError.
        return None


# ── File profiling ───────────────────────────────────────────────


def profile_file(
    project_root: str,
    source_file: str,
    budget_ms: float = 10000,
    max_per_category: int | None = None,
    passes: int = 1,
    cached_state: dict | None = None,
    full_matrix: bool = False,
    test_discovery: str = "auto",
    isolated: bool = False,
    worker_mem_limit_mb: int | None = None,
) -> list[dict]:
    """Profile all functions in a file with multi-pass convergence.

    Each function is profiled with ``passes`` rounds of sampling, each
    using a different seed. Equivalence detection is integrated into the
    evaluation loop — no post-hoc re-evaluation needed.

    When ``cached_state`` is provided (from a previous run's report),
    Layer 2 predictive priors order categories by historical survival
    rate — highest-survival first — so budget-limited runs test the
    most informative categories before less informative ones.
    """
    full_path = (
        os.path.join(project_root, source_file)
        if not os.path.isabs(source_file)
        else source_file
    )

    # Ensure src-layout packages are importable by tests
    abs_root = os.path.abspath(project_root)
    src_dir = os.path.join(abs_root, "src")
    if os.path.isdir(src_dir) and src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    try:
        with open(full_path) as f:
            tree = ast.parse(f.read(), filename=full_path)
    except (OSError, SyntaxError):
        return []

    functions = walk_functions(tree)
    func_names = [name for name, _ in functions]

    # 3-layer test discovery
    tests = discover_test_callables(
        project_root, source_file, func_names, backend=test_discovery
    )

    results: list[dict] = []
    for qualname, func_node in functions:
        cats = filter_categories(func_node)
        if not cats:
            continue

        # Layer 2: order categories by historical survival prior
        priors = prioritize_categories(cats, cached_state)
        cat_order = [p.category for p in priors]

        rel = os.path.relpath(full_path, project_root)
        func_key = f"{rel}::{qualname}"

        sr = run_function_converged(
            func_node,  # type: ignore[arg-type]  # AsyncFunctionDef has same shape
            func_key,
            cats,
            tests,
            # The live callable, so test-impact scoping can trace a coverage baseline
            # against it. None when it cannot be resolved — scoping then simply does
            # not engage (full test set, sound but slower).
            resolve_original_func(full_path, qualname),
            budget_ms=budget_ms,
            max_per_category=max_per_category,
            passes=passes,
            category_order=cat_order,
            full_matrix=full_matrix,
            source_path=full_path,
            isolated=isolated,
            worker_mem_limit_mb=worker_mem_limit_mb,
        )
        results.append(sr.to_dict())

    return results


# ── Single-function profiling ──────────────────────────────────


def profile_function(
    project_root: str,
    source_file: str,
    function_name: str,
    budget_ms: float = 10000,
    max_per_category: int | None = None,
    passes: int = 1,
    cached_state: dict | None = None,
    full_matrix: bool = False,
    test_discovery: str = "auto",
    isolated: bool = False,
    worker_mem_limit_mb: int | None = None,
) -> dict | None:
    """Profile a single function by name — the interactive/library entry point.

    Parses the file, finds the named function (supports ``Class.method``
    dotted names), discovers tests, and runs multi-pass convergence.
    Returns a full ProfilingResult dict (with kill_matrix, survivor/killed
    records, gateability) or None if the function was not found.

    This is the API that downstream consumers (LintGate, editors, MCP
    tools) should call when targeting a specific function rather than
    profiling an entire file.
    """
    full_path = (
        os.path.join(project_root, source_file)
        if not os.path.isabs(source_file)
        else source_file
    )

    abs_root = os.path.abspath(project_root)
    src_dir = os.path.join(abs_root, "src")
    if os.path.isdir(src_dir) and src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    try:
        with open(full_path) as f:
            tree = ast.parse(f.read(), filename=full_path)
    except (OSError, SyntaxError):
        return None

    functions = walk_functions(tree)
    func_names = [name for name, _ in functions]

    # Find the target function
    func_node = None
    qualname = None
    for qn, node in functions:
        if qn == function_name or qn.split(".")[-1] == function_name:
            func_node = node
            qualname = qn
            break

    if func_node is None or qualname is None:
        return None

    cats = filter_categories(func_node)
    if not cats:
        return None

    priors = prioritize_categories(cats, cached_state)
    cat_order = [p.category for p in priors]

    tests = discover_test_callables(
        project_root, source_file, func_names, backend=test_discovery
    )

    rel = os.path.relpath(full_path, project_root)
    func_key = f"{rel}::{qualname}"

    result = run_function_converged(
        func_node,  # type: ignore[arg-type]
        func_key,
        cats,
        tests,
        # See profile_file: the live callable enables test-impact scoping; None just
        # means the full test set is used.
        resolve_original_func(full_path, qualname),
        budget_ms=budget_ms,
        max_per_category=max_per_category,
        passes=passes,
        category_order=cat_order,
        full_matrix=full_matrix,
        source_path=full_path,
        isolated=isolated,
        worker_mem_limit_mb=worker_mem_limit_mb,
    )
    return result.to_dict()


# ── Per-function result cache ──────────────────────────────────


# ── Codebase profiling with formatted output ─────────────────────


def refresh_live_suite(project_root: str, path: str) -> int:
    """Re-collect ONE test file into the live suite after writing it. Returns its test count.

    The live suite is a SNAPSHOT of the collection taken when the session opened, and
    `discover_test_callables` serves it to every later caller. That is exactly right for a
    consumer that only READS a suite. It is silently wrong for one whose product is WRITING
    tests: it writes a file, re-profiles, and is handed a list that predates its own work — so
    it scores the suite it had BEFORE it did anything. Measured on a 25-mutant function: the
    written tests were on disk, passing, and killing 18, while the run that wrote them reported
    2 and asked the user to supply inputs for the 14 it had already killed. Both features are
    correct alone; only their composition is not.

    ONLY the named file is re-collected, and only ITS prior callables are replaced. A blanket
    re-collect would be worse than the bug: the collect-only backend cannot bind a
    fixture-taking test, so refreshing the whole suite would silently DROP every one of them —
    reintroducing the false-survivor bug the live session exists to prevent. Restricting the
    blast radius to the written file is safe because the writer's own output is plain
    functions: whatever it generates, IT generates, and it does not generate fixtures.

    Identity has to survive BOTH shapes a callable can arrive in, and a tag is the only thing
    that does. A live item wraps its test as ``__wrapped__`` (see
    ``pytest_runner._make_item_callable``), so its file is recoverable — but a re-collected
    parametrized case is a closure built in ``pytest_discovery``, whose ``co_filename`` is that
    module, not the test's. Reading the code object alone therefore fails to recognise what a
    PREVIOUS refresh added, and each pass appends another copy of the same tests instead of
    replacing them. Tagging what we add makes the second refresh see the first's work.

    Re-measuring the session baseline is not an extra: the baseline measures which test covers
    which line, so a suite with a new test in it has no measurement for that test, and
    `_build_test_scope` finds no covering tests to run it against. Refreshing the list without
    the baseline changes what is DISCOVERED and nothing about what is RUN — the count stays
    exactly as wrong.

    It is a SPLICE, not an invalidation, and the difference is the cost of the consumer that
    needs this at all. Invalidating answered "one file changed" by re-measuring every file, so
    a consumer that writes tests in a loop paid the whole suite per pass — `O(passes x suite)`
    for a per-file edit. Measured on Detective's own 312-test suite: converge re-traced
    1,253 tests across 4 full passes (8.4s, 60% of wall clock) to write 3; the splice re-traces
    317 (2.2s, 27%) for the same verdict and the same generated file, byte for byte. The other
    tests' coverage is a CONSTANT across a write that did not touch them, and re-measuring a
    constant is the work `trace_suite` already refuses per function.

    The unit of replacement is a test NAME, not a file — see `SessionBaseline.replaced`, which
    is where that reasoning and the id()-reuse hazard live.

    Returns 0 and does nothing when no session is live: the non-live path re-collects on every
    call already and has nothing to invalidate.
    """
    live = _LIVE_SUITE.get()
    if live is None:
        return 0
    target = os.path.abspath(path)

    def _name(c: Any) -> str:
        # The key `SessionBaseline.traced` / `.failing` / `.truncated` use — `trace_suite`
        # resolves identity through the SAME accessor, so a splice keyed here lines up with
        # what the full build wrote. Not `_origin`: a parametrized case's code object names
        # its DEFINING module, which is why the file cannot be recovered from the id.
        #
        # Since issue #16 this is a per-ITEM id, which shrinks the splice rather than widening
        # it: the `affected` set below had to include every current owner of a shared NAME,
        # because dropping one owner's entry took the other's coverage with it. Distinct ids
        # mean a written file's tests can only collide with themselves.
        return callable_test_id(c)

    # Origin resolution is the module-level contract — one resolver for every
    # consumer, so a callable shape added later cannot be recognised here and
    # missed elsewhere (or vice versa).
    _origin = callable_origin

    # `gone` is held, not just counted: it carries the ids `SessionBaseline.inert` is keyed by,
    # and holding the objects until the splice is done is what stops a freed id being reused by
    # a later allocation and barring an unrelated test from kill attribution.
    gone = [c for c in live if _origin(c) == target]
    kept = [c for c in live if _origin(c) != target]
    fresh: list[Any] = []
    try:
        from Wesker.pytest_discovery import collect_pytest_callables

        fresh = list(collect_pytest_callables(project_root, paths=[target]) or [])
    # BLE001: a failed refresh must not fail the caller's run
    except Exception:  # noqa: BLE001
        fresh = []
    for c in fresh:
        with contextlib.suppress(Exception):  # builtins/C callables reject attributes
            c.__wesker_origin__ = target
    _LIVE_SUITE.set(kept + fresh)

    from Wesker.engine import (
        _SESSION_BASELINE,
    )  # local: engine imports ci at module scope

    holder = _SESSION_BASELINE.get()
    if holder is not None:
        # Re-measure ONLY what this write changed. `traced` is keyed by test ``__name__`` and
        # UNIONS duplicates across files, so the unit of replacement is a NAME, not a file: a
        # name this file merely shares with another module cannot be dropped on its own, or the
        # other owner's coverage goes with it and every mutant it kills reads as a survivor. So
        # re-trace every CURRENT owner of an affected name — this file's new tests, plus any
        # same-named test elsewhere whose entry the drop takes with it. Normally that is exactly
        # `fresh` (a writer's output is uniquely named), and the pass is milliseconds.
        affected = {_name(c) for c in gone} | {_name(c) for c in fresh}
        holder.refresh(
            affected,
            {id(c) for c in gone},
            [c for c in kept if _name(c) in affected] + fresh,
            len(kept) + len(fresh),
        )
    return len(fresh)


def run_with_live_suite(
    project_root: str,
    fn: Callable[[], Any],
    target_files: Iterable[str] | None = None,
    paths: list[str] | None = None,
    trace_progress: Callable[[int, int, float], None] | None = None,
    trace_budget_s: float | None = _UNSET,
    trace_session_budget_s: float | None = _UNSET,
    diagnostic: dict[str, Any] | None = None,
) -> Any:
    """Run ``fn()`` inside a LIVE pytest session — the public seam for any consumer.

    THE POINT: a caller wraps its entry point ONCE and every Wesker API it calls
    underneath transparently upgrades. ``discover_test_callables`` returns the live
    suite (fixtures, conftest, setup/teardown, parametrization — nothing skipped), and
    the suite-global baseline is computed once instead of per function. No signatures
    change; no caller passes callables around; nobody outside this module needs to know
    a ContextVar exists.

    This exists because the session CANNOT be handed out and left open — pytest owns
    the loop, so the work must happen INSIDE it. That inversion of control is the one
    thing a consumer cannot paper over itself, and re-deriving it per consumer is how
    the same bug lands in three places. ``Detective``'s profiler, for one, calls
    ``discover_test_callables`` directly; without this it silently drops every
    fixture-taking test in the target suite.

    ``target_files`` are the source files about to be mutated. Given, the session
    baseline is traced once for all of them (see :class:`~Wesker.engine.SessionBaseline`).
    Omitted, only the live suite is provided and the per-function baseline stands — still
    correct, just slower.

    ``trace_budget_s`` (per test) and ``trace_session_budget_s`` (the whole pass) bound the
    baseline trace this seam runs, and default to the engine's own. They are here because the
    baseline is traced HERE: a consumer exposing budget flags of its own had nowhere to send
    them, so the values reached only the per-function path while the pass that actually traces
    the suite kept the engine defaults — a documented opt-out that could not reach the thing it
    opts out of. ``None`` is a real value meaning unbounded, so "not passed" is a distinct state
    (see ``_UNSET``) and omitting them leaves the defaults exactly as they were.

    ``trace_progress(done, total, elapsed_ms)`` reports that baseline trace. It matters MOST
    here: this is the earliest thing that happens, it traces the WHOLE suite, and it runs before
    the consumer's own reporting can print anything at all — so without it a large suite spends
    minutes at 100% CPU emitting nothing, which reads as a wedged tool rather than a working one.
    A consumer that reports its own progress must pass this too, or its first phase is invisible.

    Returns ``fn()``'s value, or ``None`` when no live session could be started (pytest
    missing, collection failed, nothing collected). ``None`` is a DISTINCT outcome and
    callers must treat it as one: falling back silently to the collect-only path is the
    exact failure this seam exists to end.
    """
    from Wesker.engine import (
        _SESSION_BASELINE,
        _SESSION_IDENTITY,
        DEFAULT_TRACE_BUDGET_S,
        DEFAULT_TRACE_SESSION_BUDGET_S,
        LazySessionBaseline,
        _live_collection_identity,
        build_session_baseline,
    )
    from Wesker.pytest_runner import run_in_session

    resolved = {
        os.path.abspath(t if os.path.isabs(t) else os.path.join(project_root, t))
        for t in (target_files or ())
    }

    # Only forward a budget the caller actually named, so the engine's own defaults stay the
    # default. Passing `None` through unconditionally would read as "unbounded" and quietly
    # remove the only bound on the baseline phase.
    budgets: dict[str, Any] = {}
    if trace_budget_s is not _UNSET:
        budgets["trace_budget_s"] = trace_budget_s
    if trace_session_budget_s is not _UNSET:
        budgets["trace_session_budget_s"] = trace_session_budget_s

    # The budgets the baseline will ACTUALLY be built under: what the caller named, else the
    # engine's own defaults — resolved HERE because `budgets` deliberately records only what was
    # named, and "not named" is not a value a consumer can key a verdict on. Published on the
    # holder (below) so a cache can ask what produced a verdict without forcing the trace that
    # would produce it. `_UNSET` never escapes this function.
    effective: tuple[float | None, float | None] = (
        budgets.get("trace_budget_s", DEFAULT_TRACE_BUDGET_S),
        budgets.get("trace_session_budget_s", DEFAULT_TRACE_SESSION_BUDGET_S),
    )

    def _body(callables: list[Any], _session: Any) -> Any:
        suite_token = _LIVE_SUITE.set(callables)
        # Bind the project root to THIS session and token-reset it on exit (#26). `_PROJECT_ROOT`
        # was set inside `build_session_baseline` but never reset at the end of the owning session,
        # so a later run in the same process relativized legacy TestIds against a stale project.
        # Bound here, at the session boundary, it is restored to the enclosing value in `finally`.
        root_token = _PROJECT_ROOT.set(os.path.abspath(project_root))

        # WITHIN-SESSION trace memo (#seam-events perf): a converge run makes MANY seed/widen passes
        # over ONE unchanging target, each `fresh=True` (bypassing the cross-run disk cache for
        # admissibility). Without this, every pass re-traces the same slow covering tests — measured:
        # seam_events re-traced its ~50s live-game tests 11× in one converge. This dict holds ONLY
        # this session's completed traces, keyed by test fingerprint; a hit is admissible (measured
        # this session, not replayed). Created HERE so it lives for the whole session and dies with
        # it — never a module global, or it becomes the stale cross-run cache `fresh` refuses.
        _within_run: dict = {}

        def _build(
            subset: list[Any] | None = None,
            fresh: bool = False,
            persist: bool = True,
            carry: Any = None,
        ) -> Any:
            # The guard lives INSIDE the closure because the closure decides when it runs. The
            # baseline RUNS the consumer's whole suite — arbitrary third-party code — and any of
            # it can leave `sys.stdout` replaced: by assigning it, or by being cut mid-
            # `redirect_stdout` so its `__exit__` reinstalls a stale buffer on the way out. The
            # engine guards each test where it runs one; this is where such a leak stops being
            # the engine's problem and becomes the CONSUMER's, because `fn()` is the caller's
            # whole program and a dead `sys.stdout` means its report goes nowhere while it exits
            # 0. Re-entering the streams as they are on entry captures whatever the pass does and
            # hands them back intact. Wrapping the STORE below instead would guard nothing: this
            # now fires lazily, from deep inside `fn()`, long after any such block had exited.
            with (
                contextlib.redirect_stdout(sys.stdout),
                contextlib.redirect_stderr(sys.stderr),
            ):
                # The CURRENT live suite, not the list this closure captured. `refresh_live_suite`
                # replaces that list when a consumer writes tests, and this may run after it —
                # rebuilding from the captured snapshot would re-measure the suite we already
                # know is out of date, which is the whole bug.
                #
                # `subset` is the partial re-measure `LazySessionBaseline.refresh` splices in
                # after a write. It goes through THIS closure, not a second one, so a partial is
                # measured under the same target files and the same budgets as the whole — the
                # one property that makes the two safe to merge. It reports no progress: the
                # phase is a handful of tests, and a "baseline traced · 3 tests" line under a
                # label that meant 312 describes the splice as if it were the suite.
                return build_session_baseline(
                    subset if subset is not None else (_LIVE_SUITE.get() or callables),
                    resolved,
                    # Every routed phase reports itself. The callback resets after each completed
                    # batch, so a seed and a later widen are two honest progress phases rather than
                    # a fast mutant "done" line followed by minutes of silence (#15, target-first).
                    trace_progress=trace_progress,
                    # The persistent cache lives under the CONSUMER's `.wesker/`, so the root has
                    # to reach it — this closure is the only place that has both. `fresh` bypasses
                    # it (`fresh=True`): a proof-facing re-observation is measured THIS session,
                    # then persisted as ROUTING evidence for another function — never relabelled as
                    # this run's admissible proof reach (#15/#20).
                    project_root=project_root,
                    fresh=fresh,
                    regime_digest=_regime,
                    within_run=_within_run,
                    # A batched widen holds persistence back per micro-batch and flushes ONCE
                    # (`LazySessionBaseline.expand(persist=False)` / `flush()`); `carry` is the
                    # merged held-back cells the flush build writes alongside its own (none).
                    persist=persist,
                    carry=carry,
                    **budgets,
                )

        # Stored, not built. Whether the suite is traced at all is now the consumer's demand:
        # a run whose own cache answers the question never triggers it, and a run that needs it
        # gets it once. See `LazySessionBaseline` for why that is where the cost belongs.
        # The pytest regime this session collected under, captured fresh HERE (#63): run_in_session
        # set the manifest during collection, BEFORE this body runs, and later per-mutant collect-only
        # discoveries overwrite that ContextVar — so a verdict's regime must be read at this point and
        # carried on the holder, not re-read at cache-key time. Scope-gated: only this live session's
        # own manifest counts (a stale collect-only one is scope 0 and yields no regime).
        from Wesker.pytest_discovery import last_session_manifest as _last_manifest

        _m = _last_manifest()
        _regime = _m.regime_digest if (_m is not None and _m.scope > 0) else ""
        # Session module-identity captured HERE (#5), at the same admissible point as the regime: it
        # is a SESSION fact (about the collection), so it is published on a session ContextVar where a
        # per-function fork or a widen splice cannot drop it — never on a mutable per-function
        # baseline. Reads the same manifest `_live_collection_identity` already keys on.
        ident_token = _SESSION_IDENTITY.set(_live_collection_identity())
        base_token = (
            _SESSION_BASELINE.set(
                LazySessionBaseline(
                    _build,
                    budgets=effective,
                    regime_digest=_regime,
                    # The files `_build` traces, so a consumer can tell when this baseline cannot
                    # answer for a function (Detective #103): real paths, the form a frame reports.
                    target_files=frozenset(os.path.realpath(p) for p in resolved),
                )
            )
            if resolved
            else None
        )
        try:
            return fn()
        finally:
            if base_token is not None:
                _SESSION_BASELINE.reset(base_token)
            _SESSION_IDENTITY.reset(ident_token)
            _PROJECT_ROOT.reset(root_token)
            _LIVE_SUITE.reset(suite_token)

    # A local diagnostic so the widen decision below can read the REASON even when the caller passed
    # none; when the caller did pass one it IS this dict, so nothing about their view changes.
    _diag: dict[str, Any] = diagnostic if diagnostic is not None else {}
    result = run_in_session(project_root, _body, paths=paths, diagnostic=_diag)
    # Widen to the whole suite ONLY when the scope found NO test to collect (`empty_collection`) —
    # the fixture-reached case where static scoping was too narrow, which is the reason this fallback
    # exists. NEVER on `collection_errors`: the reachable tests EXIST and could not be collected — a
    # broken import or missing dep in exactly the tests that pin THIS function. Widening then measures
    # the target against IRRELEVANT tests it does not reach, drags in every OTHER module's import
    # failure, and refuses against the whole GLOBAL regime — which is the per-function isolation this
    # tool exists for, inverted. Report the reachable tests' own error instead (the caller refuses
    # with it). Found dogfooding structlog: a pure log-level function refused because unrelated
    # modules needed pytest-asyncio / renderer deps its own tests never touch.
    #
    # SAFE TO RETRY (the empty case) because of the guard in `_Driver.pytest_runtestloop`: `body` is
    # the consumer's whole program — it writes test files — and `run_in_session` returns None ONLY
    # when body never ran, so the first attempt has no side effects to repeat. Never on an exception
    # (body DID run and raised).
    if result is None and paths and _diag.get("reason") == "empty_collection":
        result = run_in_session(project_root, _body, paths=None, diagnostic=_diag)
    return result


def profile_codebase_live(
    project_root: str,
    targets: list[str],
    paths: list[str] | None = None,
    diagnostic: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict | None:
    """:func:`profile_codebase`, executed inside a LIVE pytest session.

    ``diagnostic`` (W#29) receives the reason when no report comes back (``run_in_session``'s
    ``reason`` and ``detail``), so a caller refusing on ``None`` can name the cause.

    This is Wesker-as-a-mutation-tester: the whole profile runs within
    ``pytest_runtestloop``, so every mutant is judged by pytest itself — real
    fixtures, conftest, parametrization, setup/teardown, markers, and pytest's own
    pass/fail verdict. Still one collection and no subprocess per mutant, so the
    in-process cost model (and every speed claim resting on it) is unchanged.

    WHY IT MATTERS: the ordinary path collects with ``--collect-only``, which tears
    the session down immediately, leaving items whose fixtures can never be
    supplied — so ``pytest_discovery`` SKIPS every fixture-taking test. A mutant that
    only such tests could kill is then scored a survivor, and on a suite where
    collection fails outright the silent fall back to the legacy loader can invert
    the error and manufacture kills instead. Neither number is about the suite.

    A thin wrapper over :func:`run_with_live_suite`, which is the reusable seam —
    other consumers (Detective) wrap their own entry points with it rather than
    re-deriving the inversion of control.

    The report gains a ``suite`` block describing the baseline the numbers were measured
    against — see :func:`suite_health`. Without it, a run whose entire suite was already
    broken (unmet dependency, import error) is indistinguishable from a run against a
    codebase nobody had specified: both report every mutant surviving. The first is a
    broken environment and the second is a real finding, and a consumer must be able to
    tell them apart before publishing either.

    Returns ``None`` when no live session could be started. Callers MUST treat that as
    a distinct outcome and say so. ``profile_codebase`` remains available and unchanged.
    """

    def _profile_and_describe_suite() -> dict:
        report = profile_codebase(project_root, targets, **kwargs)
        health = suite_health()
        if health is not None:
            report["suite"] = health
        return report

    return run_with_live_suite(
        project_root,
        _profile_and_describe_suite,
        target_files=targets,
        paths=paths,
        diagnostic=diagnostic,
    )


def suite_health() -> dict | None:
    """What the session baseline learned about the suite, for the report.

    Only meaningful INSIDE a live session with a session baseline (i.e. called from within
    :func:`run_with_live_suite` with target files); returns ``None`` otherwise rather than
    inventing a reading.

    ``inert`` is the load-bearing number. A test that fails with the ORIGINAL code in place
    is barred from kill attribution — correctly, since it cannot testify about a mutant. But
    if that is true of the whole suite, every mutant survives and the run reports a confident
    0% "specified", which is a statement about a broken environment wearing the costume of a
    statement about the code. Surfacing the count is what lets a caller refuse to publish it.
    """
    from Wesker.engine import session_baseline

    # Resolving BUILDS the baseline if nothing has yet (see `LazySessionBaseline`). Correct here
    # rather than merely convenient: these numbers ARE the baseline, so a caller asking for them
    # is the demand, and returning "no data" because nobody happened to profile first would make
    # the answer depend on call order. Outside a live session it is still None — the honest
    # "there is no suite-global baseline to report", which is a different claim from zero.
    baseline = session_baseline()
    if baseline is None:
        return None
    return {
        "tests": baseline.n_tests,
        # Tests that fail with the unmutated original in place, and so cannot testify
        # about any mutant.
        "inert": len(baseline.inert),
        # The narrower, nameable subset: an assertion that fails on correct code is a
        # WRONG EXPECTATION, and a human can act on the name.
        "failing_on_baseline": list(baseline.failing),
        # Tests whose coverage trace was cut short by the trace budget — their line
        # coverage is under-counted by construction.
        "trace_truncated": len(baseline.truncated),
    }


def is_truncated_measurement(coverage_depth: str, budget_exhausted: bool) -> bool:
    """Whether one function's profile is a TRUNCATED/INVALID measurement the completeness gate must
    drop rather than count (Wesker #14, aggregation layer).

    The rollup previously counted only ``budget_exhausted``, so a run the engine had already flagged
    non-gateable for a CONTAINMENT reason — an uncontained worker, ``coverage_depth="cut"`` with
    ``budget_exhausted=False`` — sailed through: ``total_truncated=0``, ``spec_pct=100``, gate None.
    The containment signal was computed correctly and then dropped before the badge decision, the
    exact measurement/decision gap. The gate now consumes the engine's own ``coverage_depth`` — "cut"
    is the universal invalid marker (budget OR containment, both paths) — so no invalid measurement
    reaches the badge as a completeness number. Pure — Detective-pinned."""
    return coverage_depth == "cut" or budget_exhausted


def truncation_cause(coverage_depth: str, budget_exhausted: bool) -> str:
    """WHY one function's profile was cut, named for the remedy it needs (pure).

    `is_truncated_measurement` answers whether a profile may be counted. A refusal built on that
    alone can say how many functions were cut but not what to do about them, and the remedies
    differ — one of them is not a budget at all. (A mutant the memory cap stopped is NOT a cause here
    since W#45: it is one mutant with no verdict, named by `unresolved_causes` as `memory_cut`; the
    function's other mutants were evaluated.)

      "budget"         the function ran past its budget before its selected mutants were all
                       evaluated. When the budget ran out, containment is not recorded separately,
                       so this code makes no claim that the worker was contained.
      "uncontained"    a timed-out test could not be stopped — blocked outside the interpreter — and
                       the profile stopped there (#14). More budget cannot fix it.
      "not_truncated"  a measurement the rollup counts.

    Decided from the fields `ProfilingResult.to_dict` emits, so the rollup reads the engine's own
    record rather than re-deriving a narrower one.
    """
    if not is_truncated_measurement(coverage_depth, budget_exhausted):
        return "not_truncated"
    if budget_exhausted:
        return "budget"
    return "uncontained"


# Every disposition `engine.mutant_disposition` can return outside `SCORED_DISPOSITIONS`, with the part
# of the rollup that owns it (W#51). The rollup used to read two dispositions by name. So a third,
# Detective #105's `write_outside_authority`, left the denominator and was named nowhere: a function
# whose test's write was prevented reported `total_unresolved: 0`. Totality is tested against
# `mutant_disposition` itself, and `unresolved_causes` reads a disposition this table does not know as
# unresolved under its own name: a new one can refuse the badge, but it can no longer vanish.
#
#   "unresolved"  evaluated in full, but no verdict, so it is missing from both sides of the ratio.
#                 Counted in `total_unresolved`, named per function in `unresolved_functions`, and
#                 refused by the badge under its own remedy (`_UNRESOLVED_REMEDIES`).
#   "truncated"   the run itself stopped short; `truncation_cause` owns it at the function level.
#   "harness"     the outcome measures the harness, not the suite: the mutant was never built, never
#                 installed, never entered, or the test it needed runs the engine and was refused
#                 before it could wait for itself. It leaves the ratio, as it always has, and since
#                 W#54 the rollup says so: `harness_dispositions` names what a function holds,
#                 `total_harness_mutants` / `harness_mutants` count it, `harness_functions` names it
#                 and `describe_harness` renders it beside the kill rate. The badge does not gate on it.
UNSCORED_ROLLUP: tuple[tuple[str, str], ...] = (
    ("undetermined", "unresolved"),
    ("diverged", "unresolved"),
    (MEMORY_CUT, "unresolved"),
    (WRITE_OUTSIDE_AUTHORITY, "unresolved"),
    (ORIGINAL_ALSO_FAILS, "unresolved"),
    ("cut", "truncated"),
    ("harness_error", "harness"),
    ("not_installed", "harness"),
    ("not_entered", "harness"),
    ("nested_measurement", "harness"),
)


def unresolved_causes(unscored_by: dict) -> tuple[str, ...]:
    """Every no-verdict cause a function evaluated in FULL still holds, in table order (#27, W#51; pure
    — pinned).

    Truncation answers whether the RUN stopped short. This answers the other question a completeness
    number depends on: whether every evaluated mutant reached a verdict. The two used to share one
    signal — a per-mutant outcome set ``coverage_depth="cut"`` — so a function whose every mutant
    was evaluated was refused as "only PARTIALLY evaluated" under the remedy for a test that could
    not be stopped, which is false of both. They are separate facts with separate remedies:

      "undetermined"             a mutant reached the wall-clock bound without a verdict: no kill, no
                                 survival, nothing established. First, because it has no evidence at all.
      "diverged"                 a mutant exceeded a deterministic step budget relative to the
                                 original's iterations: budget-relative evidence, never a kill and
                                 never proof of nontermination.
      "memory_cut"               the isolated worker's address-space cap stopped a mutant (W#45): a stop
                                 by a budget, which proves nothing about the value, so it is neither
                                 a kill nor a survivor. One mutant, never the function: the worker is
                                 replaced and the function's other mutants are evaluated.
      "write_outside_authority"  a test run against the mutant tried to write outside its write
                                 authority and the write was prevented before it landed, so the test
                                 was never observed to pass or fail (W#51).
      "original_also_fails"      every test that failed under the mutant fails the same way against the
                                 ORIGINAL in the same process state (#55): those tests detected
                                 nothing, so the mutant is neither killed nor survived.
      a disposition `UNSCORED_ROLLUP` does not know, under its own name, after the known ones: an
                                 unmapped outcome is never read as a verdict.
      ()                         every evaluated mutant reached a verdict (the "truncated" and
                                 "harness" dispositions are owned elsewhere in the table).

    ALL present causes, not the first. A function holding both undetermined and write-refused mutants
    used to be listed under one cause with that cause's mutants only, so the others were named nowhere.

    Read off ``unscored_by``, the per-disposition counts `ProfilingResult.to_dict` emits, so the
    rollup consumes the engine's record instead of re-deriving it.
    """
    owners = dict(UNSCORED_ROLLUP)
    present = {disposition for disposition, count in unscored_by.items() if count}
    known = [
        d for d, owner in UNSCORED_ROLLUP if owner == "unresolved" and d in present
    ]
    return (*known, *sorted(present - owners.keys()))


def harness_dispositions(unscored_by: dict) -> tuple[str, ...]:
    """Every harness disposition a function holds, in table order (W#54, pure — pinned).

    The third owner in `UNSCORED_ROLLUP`. The rollup named the "unresolved" and "truncated" owners and
    dropped "harness", so a function whose mutants were never built, installed or entered reported a
    kill rate over the rest with nothing saying that some had left the denominator, or how many. This
    is `unresolved_causes` for that owner: the dispositions come from ``unscored_by`` (the per-
    disposition counts `ProfilingResult.to_dict` emits), a zero count is absence and not a finding,
    and a disposition the table does not know is not read here: `unresolved_causes` owns it.
    """
    present = {disposition for disposition, count in unscored_by.items() if count}
    return tuple(
        d for d, owner in UNSCORED_ROLLUP if owner == "harness" and d in present
    )


def harness_standing(recorded: bool, harness_mutants: int) -> str:
    """What a report says about the mutants the harness kept out of its kill rate (W#54, pure — pinned).

    Absence and emptiness never render alike (COMMUNICATING_DETERMINISM §4):

      "not_recorded"  the report carries no harness record at all (written before W#54): nothing is
                      claimed about whether any mutant left the denominator.
      "none"          the report records the harness and no mutant left the ratio for that reason.
      "left_ratio"    ``harness_mutants`` mutants left the ratio: the kill rate is over the rest.
    """
    if not recorded:
        return "not_recorded"
    return "left_ratio" if harness_mutants > 0 else "none"


def memory_rollup_standing(isolated: bool, limit_mb: int, standings: list[str]) -> str:
    """What the run can say about memory, as one named code (W#45, pure — pinned).

    ``standings`` is each function's own ``memory_standing`` (``enforced``, ``telemetry_only``, ``cut``
    or ``n/a``); a ``cut`` function held its cap, which is how it was cut. ``limit_mb`` is the cap the
    caller passed (0 when none). The codes carry different remedies and never share a sign:

      "unbounded"       not isolated, no cap given: no per-mutant memory bound exists on this path.
      "limit_ignored"   not isolated but a cap was given: the cap was NOT applied.
      "no_limit"        isolated without a cap: the workers run uncapped.
      "enforced"        isolated; the OS accepted the cap for every function that ran a worker.
      "telemetry_only"  isolated; the OS refused the cap for every function: observed, not bounded.
      "partial"         isolated; some functions held the cap and some did not.
      "none_measured"   isolated with a cap, and no function recorded a standing.
    """
    if not isolated:
        return "limit_ignored" if limit_mb > 0 else "unbounded"
    if limit_mb <= 0:
        return "no_limit"
    held = sum(1 for s in standings if s in ("enforced", "cut"))
    refused = sum(1 for s in standings if s == "telemetry_only")
    if held and refused:
        return "partial"
    if held:
        return "enforced"
    return "telemetry_only" if refused else "none_measured"


def describe_memory(mutation: dict) -> str:
    """The memory line that stands beside the kill rate (W#45, pure).

    Says what bounds a runaway mutant on THIS run, and when a requested cap did not land says that it
    was not applied and what that means. Absence is not a value: a report with no record says so.
    """
    code = mutation.get("memory_standing")
    if not code:
        return "Memory: not recorded in this report — nothing is claimed about a memory bound."
    mb = mutation.get("memory_limit_mb") or 0
    counts = mutation.get("memory_standings") or {}
    refused = counts.get("telemetry_only", 0)
    if code == "unbounded":
        return (
            "Memory: NOT bounded. This run is not --isolated, so no per-mutant memory cap exists; a "
            "mutant that allocates without bound in a callee or in C is stopped only by the wall "
            "clock (the per-mutant timeout and --budget), which cannot interrupt one huge allocation "
            "and can exhaust this machine. `--isolated --mem-limit-mb N` is the per-mutant bound."
        )
    if code == "limit_ignored":
        return (
            f"Memory: --mem-limit-mb {mb} was NOT applied: it takes effect only with --isolated, so "
            "no per-mutant memory cap exists on this run (the wall clock is the only bound)."
        )
    if code == "no_limit":
        return "Memory: isolated workers ran with NO memory cap (no limit was given)."
    if code == "enforced":
        return (
            f"Memory: enforced at {mb} MB per isolated worker. A mutant over the cap is a named "
            "cut, never a kill."
        )
    if code == "telemetry_only":
        return (
            f"Memory: the {mb} MB cap was requested but NOT applied on this platform (the OS refused "
            "RLIMIT_AS) — memory is observed, not bounded. A runaway mutant is not stopped by the "
            "cap, will not be recorded as a memory cut, and can exhaust this machine. Run where the "
            "OS accepts the limit (Linux) or inside a container with a memory limit."
        )
    if code == "partial":
        return (
            f"Memory: the {mb} MB cap held for some functions and was NOT applied for {refused} "
            "(the OS refused RLIMIT_AS): those functions' memory was observed, not bounded."
        )
    return f"Memory: a {mb} MB cap was requested; no function recorded whether it held."


# What each harness disposition means for the reader of a kill rate, and what a named `not_entered` cause
# asks of them. None is a test result: the mutant never reached a verdict about the suite.
_HARNESS_MEANINGS = (
    (
        "harness_error",
        "never built: Wesker could not construct the mutant, so no test ran against it.",
    ),
    (
        "not_installed",
        (
            "built, but no call site was rebound to it (a wrapped or cached target the install "
            "cannot patch), so no test could see it."
        ),
    ),
    (
        "not_entered",
        "installed, but no test entered it; the cause is named per function below.",
    ),
    (
        "nested_measurement",
        (
            "a test the verdict needed runs the engine and its nested measurement was refused; "
            "measure that test in a killable worker (`--isolated`)."
        ),
    ),
)

_NOT_ENTERED_CAUSE_NOTES = {
    "not_reached": "no test reaches the function: route one to it",
    "decorator_wrapper": "a wrapper bound in a module calls the original",
    "captured_at_import": "a module-level constant or registry holds the original",
    "pre_bound_reference": "a module binds the original under another name",
    "holder_not_found": "tests reached it, no holder found",
    "no_reach_data": "no complete trace says whether the tests reached it",
}


def describe_harness(mutation: dict, limit: int = 20) -> str:
    """The harness line that stands beside a kill rate, or "" never: every report says one thing (W#54, pure).

    One renderer for every text surface that prints a ratio (`python -m Wesker`, `Wesker.metrics`, the
    Action's step summary), so none can drop the mutants that left the denominator. Counted per
    disposition, each function named, and `not_entered` carrying its named cause (#18).
    """
    recorded = "harness_functions" in mutation
    total = int(mutation.get("total_harness_mutants", 0) or 0)
    standing = harness_standing(recorded, total)
    if standing == "not_recorded":
        return "Harness: not recorded in this report — nothing is claimed about mutants kept out of the kill rate."
    if standing == "none":
        return "Harness: 0 mutants left the kill rate (none unbuilt, uninstalled, unentered or refused)."
    by = mutation.get("harness_mutants") or {}
    counted = ", ".join(f"{d} {by[d]}" for d, _ in _HARNESS_MEANINGS if by.get(d))
    n_fn = int(mutation.get("total_harness", 0) or 0)
    lines = [
        (
            f"Harness: {total} mutant(s) in {n_fn} function(s) are NOT in the kill rate "
            f"({counted}) — they measure the harness, not your tests."
        )
    ]
    entries = mutation.get("harness_functions") or []
    for disposition, meaning in _HARNESS_MEANINGS:
        group = [e for e in entries if e.get("disposition") == disposition]
        if not group:
            continue
        lines.append(f"  {disposition} [{by.get(disposition, 0)}] {meaning}")
        for e in group[:limit]:
            causes = e.get("causes") or {}
            named = ", ".join(
                f"{c} {n} ({_NOT_ENTERED_CAUSE_NOTES.get(c, 'cause not described')})"
                for c, n in sorted(causes.items())
            )
            lines.append(
                f"    {e.get('function_key') or '?'} — {e.get('count', 0)}"
                + (f": {named}" if named else "")
            )
        if len(group) > limit:
            lines.append(f"    … and {len(group) - limit} more")
    return "\n".join(lines)


# The remedy each cause needs, in the order a reader should act on them: a worker that could not be
# stopped is the one no budget fixes, so it comes first.
_TRUNCATION_REMEDIES = (
    (
        "uncontained",
        (
            "A timed-out test could not be stopped (it was blocked outside the interpreter, and not "
            "on a child process, which Wesker kills), so it is STILL RUNNING in this process. It "
            "shares the working directory, environment, standard streams and patched module "
            "attributes, and runs the unwinding of its test (monkeypatch undo, fixture teardown) "
            "whenever its blocking call returns, so no measurement taken while it lives is clean. "
            "A larger budget will not help: bound the blocking call at the place named, or run "
            "that test in a killable process (`--isolated`)."
        ),
    ),
    (
        "budget",
        (
            "The function ran past its budget, which applies to each function separately. Raise "
            "`budget`; a truncated run is a sample, never a completeness measurement."
        ),
    ),
)


# What a baseline marker stands for when no single test could be named (see engine._containment_lost).
_BASELINE_MARKERS = {
    "session_baseline": "the session's baseline trace",
    "baseline_sizing": "the baseline timing run",
}


def _blocked_at(entry: dict) -> str:
    """``" — blocked at <site>"`` when the entry says where its worker is parked, else "" (W#29, pure)."""
    site = str(entry.get("where") or "")
    return f" — blocked at {site}" if site else ""


def _describe_containment_lost(lost: list[dict], limit: int = 3) -> list[str]:
    """The lines naming what could not be stopped for one cut function (pure).

    A baseline entry names the test whose traced run outlived the stop; a mutation entry names the
    test and the mutant it was running. At most ``limit`` entries, then a count of the rest.
    """
    lines: list[str] = []
    for entry in lost[:limit]:
        test = str(entry.get("test") or "")
        if entry.get("phase") == "baseline":
            where = _BASELINE_MARKERS.get(test) or (
                (test or "an unnamed test") + ", in the baseline trace"
            )
            lines.append(f"    could not stop: {where}{_blocked_at(entry)}")
        else:
            lines.append(
                f"    could not stop: {test or 'an unnamed test'}, running mutant "
                f"{entry.get('mutant') or entry.get('mutant_id') or '?'} "
                f"(line {entry.get('mutated_line', '?')}){_blocked_at(entry)}"
            )
    if len(lost) > limit:
        lines.append(f"    … and {len(lost) - limit} more")
    return lines


def describe_truncation(truncated: list[dict], limit: int = 20) -> str:
    """The cut functions, grouped by cause, each group under the remedy it needs (pure).

    One renderer for both places a truncated run is reported, the Action's refusal and the CLI's
    warning, so the two cannot describe the same cut differently. An empty list renders as "": a
    report written before the functions were recorded carries only a count. Under each function,
    `containment_lost` names what could not be stopped: the test, and the mutant it was running.
    """
    remedies = dict(_TRUNCATION_REMEDIES)
    known = [cause for cause, _ in _TRUNCATION_REMEDIES]
    recorded = {str(t.get("cause", "")) for t in truncated}
    blocks: list[str] = []
    for cause in known + sorted(recorded - set(known)):
        group = [t for t in truncated if str(t.get("cause", "")) == cause]
        if not group:
            continue
        header = (
            remedies.get(cause) or "Cut, cause not recorded: " + (cause or "none") + "."
        )
        lines = [f"{header} [{len(group)}]"]
        for t in group[:limit]:
            seconds = float(t.get("elapsed_ms") or 0.0) / 1000
            lines.append(
                f"  {t.get('function_key') or '?'} — {seconds:.1f} s, "
                f"{t.get('tested', 0)}/{t.get('universe', 0)} mutants evaluated"
            )
            lines.extend(_describe_containment_lost(t.get("containment_lost") or []))
        if len(group) > limit:
            lines.append(f"  … and {len(group) - limit} more")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def unreached_entries(result: dict) -> list[dict]:
    """The survivors of one function that NO test ran against, as a rollup entry (pure).

    ``[{"function_key", "count", "of"}]`` when at least one survivor record carries
    ``reach == "no_test_ran"`` (`engine.survivor_reach`), else ``[]``. Absence of the field (a record
    from the isolated path or an older engine) is not "tests ran" and is not counted as "no test ran":
    the entry exists only on a positive reading.
    """
    records = result.get("survivor_records") or []
    n = sum(1 for r in records if r.get("reach") == "no_test_ran")
    if not n:
        return []
    return [
        {
            "function_key": result.get("function_key", ""),
            "count": n,
            "of": int(result.get("total_mutants", 0)),
        }
    ]


def describe_unreached(entries: list[dict], limit: int = 10) -> str:
    """The note for survivors that no test ran against, or "" when there are none (pure)."""
    if not entries:
        return ""
    total = sum(int(e.get("count", 0)) for e in entries)
    lines = [
        (
            f"  .. NOTE: {total} surviving mutant(s) in {len(entries)} function(s) had NO test run "
            "against them: no usable test executes that code in this process (none exists, the "
            "tests that do fail on the unmutated code and are barred, or they reach it only through "
            "a subprocess, as the isolated worker's do). They are counted unpinned; whether the "
            "suite pins them is not measured here."
        )
    ]
    for e in entries[:limit]:
        lines.append(
            f"     {e.get('function_key') or '?'} — {e.get('count', 0)}/{e.get('of', 0)} mutants"
        )
    if len(entries) > limit:
        lines.append(f"     … and {len(entries) - limit} more")
    return "\n".join(lines)


def completeness_warnings(mutation: dict) -> str:
    """The warnings a codebase rollup's ratio must carry beside it, or "" when it needs none (W#51, pure).

    One renderer for every text surface that prints the rollup: `python -m Wesker` and
    `Wesker.metrics`. A cut function's unevaluated mutants and an unresolved function's no-verdict
    mutants are missing from BOTH sides of the ratio. Before W#51 only `Wesker.metrics` said so, and
    `python -m Wesker` printed the bare kill rate and exited 0 with the cause named nowhere.
    """
    lines: list[str] = []
    truncated = mutation.get("total_truncated", 0)
    if truncated:
        # The percentage is a sample of whatever was cheap to reach, not a mutation score. Each
        # cut function is named under the remedy its cause needs, in the Action refusal's words.
        lines += [
            f"  !! WARNING: {truncated} function(s) were only PARTIALLY evaluated — the",
            "     kill rate below is a partial result, not a mutation score.",
        ]
        detail = describe_truncation(mutation.get("truncated_functions") or [])
        lines += ["     " + ln for ln in detail.splitlines()]
    unresolved = mutation.get("total_unresolved", 0)
    if unresolved:
        # Evaluated in full, but with mutants that reached no verdict: missing from both sides of
        # the ratio like a truncated run's, and named under their own remedy (#27).
        lines += [
            f"  !! WARNING: {unresolved} function(s) hold mutants with no verdict — the kill",
            "     rate below leaves those questions out of both sides of the ratio.",
        ]
        detail = describe_unresolved(mutation.get("unresolved_functions") or [])
        lines += ["     " + ln for ln in detail.splitlines()]
    note = describe_unreached(mutation.get("unreached_functions") or [])
    if note:
        lines.append(note)
    return "\n".join(lines)


# The remedy each unresolved cause in `UNSCORED_ROLLUP` needs. None is a budget problem by default: a
# larger budget helps an undetermined mutant only when it was merely slow, never a diverged one, and
# never a prevented write, whose repair is in the test.
_UNRESOLVED_REMEDIES = (
    (
        "undetermined",
        (
            "A mutant reached the wall-clock bound without a verdict — no kill and no survival, so "
            "its question is missing from both sides of the ratio. Most often the mutant does not "
            "terminate on a test's input: a deterministic step budget decides that, and more budget "
            "helps only a mutant that was merely slow."
        ),
    ),
    (
        "diverged",
        (
            "A mutant exceeded the deterministic step budget relative to the original's iterations "
            "— budget-relative evidence, never a kill and never proof of nontermination, so its "
            "question is missing from both sides of the ratio."
        ),
    ),
    (
        MEMORY_CUT,
        (
            "A mutant hit the isolated worker's memory cap (`--mem-limit-mb`) — a stop by a budget, "
            "which proves nothing about the value: it is neither killed nor survived, so its "
            "question is missing from both sides of the ratio. The worker was replaced and every "
            "other mutant of the function was evaluated. A runaway mutant (unbounded allocation) "
            "is rightly stopped; raise `--mem-limit-mb` only if the cap is below what the tests "
            "legitimately need."
        ),
    ),
    (
        WRITE_OUTSIDE_AUTHORITY,
        (
            "A test run against the mutant tried to write outside its write authority (the "
            "session's pytest temporary directory, or a temporary entry the test created). The "
            "write was prevented before it landed, so the test was never observed to pass or fail "
            "and the mutant's question is missing from both sides of the ratio. Keep the test's "
            "writes inside its temporary directory (resolve relative paths there, e.g. "
            "monkeypatch.chdir(tmp_path)) to measure it."
        ),
    ),
    (
        ORIGINAL_ALSO_FAILS,
        (
            "Every test that failed under the mutant fails the same way against the ORIGINAL in "
            "the same process state, so none of them detected a difference and the mutant's "
            "question is missing from both sides of the ratio. A mutant that wrote into shared "
            "state a copy of the arguments cannot reach (a module global, a class attribute, a "
            "file) leaves every later test failing whatever the code under it is. Make the test "
            "build that state itself (a fixture, a copy), so each run starts from the same one."
        ),
    ),
)


def describe_unresolved(unresolved: list[dict], limit: int = 20) -> str:
    """The functions holding mutants with no verdict, grouped by cause under its remedy (pure).

    The sibling of `describe_truncation`, for a run that was NOT cut: one renderer for the Action's
    refusal and the CLI's warning, naming each function and the mutants that reached no verdict.
    """
    remedies = dict(_UNRESOLVED_REMEDIES)
    known = [cause for cause, _ in _UNRESOLVED_REMEDIES]
    recorded = {str(u.get("cause", "")) for u in unresolved}
    blocks: list[str] = []
    for cause in known + sorted(recorded - set(known)):
        group = [u for u in unresolved if str(u.get("cause", "")) == cause]
        if not group:
            continue
        header = (
            remedies.get(cause) or f"No verdict, cause not recorded: {cause or 'none'}."
        )
        lines = [f"{header} [{len(group)}]"]
        for u in group[:limit]:
            mutants = [str(m) for m in (u.get("mutants") or [])]
            named = ", ".join(mutants[:5]) + (
                f", … +{len(mutants) - 5}" if len(mutants) > 5 else ""
            )
            lines.append(
                f"  {u.get('function_key') or '?'} — {named or 'mutants not recorded'}"
            )
        if len(group) > limit:
            lines.append(f"  … and {len(group) - limit} more")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def _harness_entries(r: dict) -> list[dict]:
    """One entry per harness disposition one function's result holds (W#54).

    ``count`` is the engine's own tally (``unscored_by``); ``mutants`` names them from
    ``unscored_records``; a ``not_entered`` entry carries its per-cause counts (``not_entered_causes``).
    """
    entries: list[dict] = []
    by = dict(r.get("unscored_by") or {})
    for disposition in harness_dispositions(by):
        entry: dict = {
            "function_key": r.get("function_key", ""),
            "disposition": disposition,
            "count": int(by[disposition]),
            "mutants": [
                str(u.get("mutant_id", "?"))
                for u in (r.get("unscored_records") or [])
                if u.get("disposition") == disposition
            ],
        }
        if disposition == "not_entered":
            entry["causes"] = dict(r.get("not_entered_causes") or {})
        entries.append(entry)
    return entries


def _harness_totals(entries: list[dict]) -> dict[str, int]:
    """Mutants per harness disposition across the run, in table order (W#54)."""
    totals: dict[str, int] = {}
    for disposition, owner in UNSCORED_ROLLUP:
        if owner != "harness":
            continue
        n = sum(e["count"] for e in entries if e["disposition"] == disposition)
        if n:
            totals[disposition] = n
    return totals


def profile_codebase(
    project_root: str,
    targets: list[str],
    budget_ms_per_file: float = 10000,
    max_per_category: int | None = None,
    passes: int = 1,
    *,
    verbose: bool = True,
    isolated: bool = False,
    worker_mem_limit_mb: int | None = None,
    progress: IO[str] | None = None,
) -> dict:
    """Profile all functions across multiple files with multi-pass convergence.

    Automatically loads cached state from ``.wesker/mutation_report.json``
    (written by previous runs) to enable Layer 2 predictive priors. On
    first run, all category priors are uniform; subsequent runs prioritize
    categories with historically higher survival rates.

    Args:
        max_per_category: Per-category mutant budget. ``None`` (the default) is
            DOF mode: the budget is derived per function from its own degrees of
            freedom (``engine.dimension_budget``), so one pass covers every
            behavioral dimension exactly once — no constant to tune, and no
            budget spent re-covering a dimension already pinned. ``0`` tests
            every mutant (exhaustive); a positive int pins an explicit budget.
        passes: Convergence passes per function. In DOF mode one pass already
            reaches full DOF coverage, so extra passes deepen WITHIN covered
            dimensions (a second mutant per dimension, a third, …) rather than
            reaching new ones — they buy kill evidence, not coverage.
        progress: where the per-file progress lines go (W#52). ``None`` is ``sys.stdout`` as it
            stands at each line. A caller that measures code able to close or redirect fd 1 and
            ``sys.stdout`` (the Action, measuring Wesker with Wesker's own tests) passes a stream on a
            descriptor it duplicated BEFORE profiling, so the run's own output survives whatever the
            measured code does to the process's streams.
    """

    dropped_progress = 0

    def say(text: str = "", end: str = "\n") -> None:
        # Progress never costs the measurement: a line that cannot be written is dropped, because the
        # report is written by the caller, after it re-enters its streams. A dropped line is COUNTED,
        # and the count is in the report: a log with a hole in it must say that it has one.
        nonlocal dropped_progress
        try:
            print(text, end=end, file=progress, flush=True)
        except (OSError, ValueError):
            dropped_progress += 1

    # Layer 2: load historical priors from previous run
    cached_state = _load_cached_state(project_root)
    if verbose and cached_state and cached_state.get("per_category"):
        n_cats = len(cached_state["per_category"])
        say(f"  {_DIM}(loaded {n_cats}-category priors from previous run){_RESET}")

    total_killed = 0
    total_mutants = 0
    total_equivalent = 0
    total_candidates = 0
    total_truncated = 0
    truncated_functions: list[dict] = []
    unresolved_functions: list[dict] = []
    harness_functions: list[dict] = []
    unreached_functions: list[dict] = []
    memory_standings: list[str] = []
    total_universe = 0
    total_dof = 0
    total_dof_covered = 0
    total_dof_pinned = 0
    total_functions = 0
    per_file: dict[str, dict] = {}
    global_cats: dict[str, dict] = {}
    # The actionable half of the report. Per-function results carry a record for every
    # surviving mutant — the source line and the behavioral dimension no test pins — and the
    # file-level aggregation below reduces them to counts. Collected here so the report can
    # say WHERE a specification is incomplete, not merely how much of it is: a count is a
    # score, a located dimension is a task. Without this the survivors exist only inside this
    # loop and are discarded when it ends.
    survivors: list[dict] = []
    start = time.monotonic()

    for i, target in enumerate(targets, 1):
        if verbose:
            short = target.rsplit("/", 1)[-1]
            say(f"  {_DIM}[{i}/{len(targets)}]{_RESET} {short}", end="")

        file_start = time.monotonic()
        results = profile_file(
            project_root,
            target,
            budget_ms=budget_ms_per_file,
            max_per_category=max_per_category,
            passes=passes,
            cached_state=cached_state,
            isolated=isolated,
            worker_mem_limit_mb=worker_mem_limit_mb,
        )
        file_ms = (time.monotonic() - file_start) * 1000

        file_killed = sum(r.get("total_killed", 0) for r in results)
        file_total = sum(r.get("total_mutants", 0) for r in results)
        # PROVEN equivalents (B-classes): the one count the kill rate excludes. The candidates stay
        # in its denominator and are counted apart, so the rate can name them.
        file_equiv = sum(r.get("total_equivalent", 0) for r in results)
        file_candidates = sum(r.get("total_candidate_equivalent", 0) for r in results)
        file_universe = sum(r.get("universe_size", 0) for r in results)
        file_dof = sum(r.get("dof_total", 0) for r in results)
        file_dof_covered = sum(r.get("dof_covered", 0) for r in results)
        file_dof_pinned = sum(r.get("dof_pinned", 0) for r in results)
        total_killed += file_killed
        total_mutants += file_total
        total_equivalent += file_equiv
        total_candidates += file_candidates
        total_universe += file_universe
        total_dof += file_dof
        total_dof_covered += file_dof_covered
        total_dof_pinned += file_dof_pinned
        total_functions += len(results)
        # A function whose budget ran out was only PARTIALLY evaluated: its unevaluated
        # mutants are absent from both numerator and denominator, so the ratio is a
        # sample of the cheap-to-reach mutants, not a mutation score. Aggregated here
        # because the per-function flag never reached the report — a truncated run and a
        # complete one published byte-identical badges.
        # #14 (aggregation): consume the engine's COMPUTED signal, not a budget-only proxy. A run cut
        # for CONTAINMENT (an uncontained worker: coverage_depth="cut", budget_exhausted=False) is a
        # truncated measurement too — counting only budget_exhausted dropped it before the gate.
        # Each cut is recorded with its cause, so a refusal can name the function and the remedy
        # rather than only count them.
        for r in results:
            # The third owner (W#54): mutants the harness kept out of the ratio. Counted for EVERY
            # function, a cut one included: the cut below names the function's unevaluated mutants,
            # these were evaluated and are outside the ratio for another reason.
            harness_functions.extend(_harness_entries(r))
            unreached_functions.extend(unreached_entries(r))
            memory_standings.append(str(r.get("memory_standing", "n/a")))
            cause = truncation_cause(
                r.get("coverage_depth", ""),
                bool(r.get("budget_exhausted")),
            )
            if cause != "not_truncated":
                truncated_functions.append(
                    {
                        "function_key": r.get("function_key", ""),
                        "cause": cause,
                        "elapsed_ms": r.get("elapsed_ms", 0.0),
                        "tested": r.get("total_mutants", 0),
                        "universe": r.get("universe_size", 0),
                        "containment_lost": list(r.get("containment_lost") or []),
                    }
                )
                continue
            # A run that was NOT cut can still hold mutants with no verdict (#27). Before the depth
            # stopped calling them a cut, they reached this gate as "truncated", named under the
            # wrong remedy (a test that could not be stopped); now they reach it under their own.
            # One entry per cause the function holds (W#51), each naming that cause's own mutants.
            for unresolved in unresolved_causes(dict(r.get("unscored_by") or {})):
                unresolved_functions.append(
                    {
                        "function_key": r.get("function_key", ""),
                        "cause": unresolved,
                        "mutants": [
                            str(u.get("mutant_id", "?"))
                            for u in (r.get("unscored_records") or [])
                            if u.get("disposition") == unresolved
                        ],
                    }
                )
        total_truncated = len(truncated_functions)

        # Carry each survivor up with the function it came from. ``function_key`` is
        # "path::qualname", so the record is self-locating: file, line, and the dimension
        # left unspecified — everything an annotation or a SARIF result needs, and nothing
        # a consumer would have to re-derive.
        # value_survivor_records, NOT survivor_records: this report's headline is `spec_pct`,
        # which counts assertion kills alone, so the gap it names has to be the VALUE-
        # unspecified set — true survivors plus the crash/timeout kills that ran the code
        # without ever checking what it returned. Listing only true survivors would report a
        # gap and then name none of it. Falls back to the raw records for a result produced by
        # a path that does not distinguish them.
        for r in results:
            key = r.get("function_key", "")
            records = r.get("value_survivor_records") or r.get("survivor_records", [])
            for rec in records:
                survivors.append({**rec, "function_key": key})

        # Aggregate per-category stats for the report (feeds next run's priors)
        for r in results:
            for cat_data in r.get("per_category", []):
                cat_name = cat_data.get("category", "")
                if not cat_name:
                    continue
                agg = global_cats.setdefault(
                    cat_name,
                    {
                        "category": cat_name,
                        "total": 0,
                        "killed": 0,
                        "survived": 0,
                        "equivalent": 0,
                        "candidate_equivalent": 0,
                    },
                )
                agg["total"] += cat_data.get("total", 0)
                agg["killed"] += cat_data.get("killed", 0)
                agg["survived"] += cat_data.get("survived", 0)
                agg["equivalent"] += cat_data.get("equivalent", 0)
                agg["candidate_equivalent"] += cat_data.get("candidate_equivalent", 0)

        if file_total > 0:
            # The one derivation (`rates.kill_rate`): a file whose every scored mutant is a PROVEN
            # equivalent is `none_scored`, never 100; one whose survivors are candidates reads their
            # survival in the rate.
            kill_pct = kill_rate(file_killed, file_total, file_equiv)
            per_file[target] = {
                "functions": len(results),
                "killed": file_killed,
                "total": file_total,
                "equivalent": file_equiv,
                "candidate_equivalent": file_candidates,
                "universe": file_universe,
                "dof": file_dof,
                "dof_covered": file_dof_covered,
                "dof_pinned": file_dof_pinned,
                "spec_pct": rate_pct(file_dof_pinned, file_dof),
                "kill_pct": kill_pct,
                "elapsed_ms": round(file_ms),
            }
            if verbose:
                c = _pct_color(kill_pct)
                equiv_note = (
                    f" {_DIM}({file_equiv} proven equiv){_RESET}" if file_equiv else ""
                ) + (
                    f" {_DIM}({file_candidates} candidate equiv){_RESET}"
                    if file_candidates
                    else ""
                )
                coverage = (
                    f" {_DIM}[{file_total}/{file_universe}]{_RESET}"
                    if file_universe > file_total
                    else ""
                )
                say(
                    f" {c}{file_killed}/{file_total}{_RESET}{equiv_note}{coverage}"
                    f" {_DIM}{file_ms:.0f}ms{_RESET}"
                )
        else:
            if verbose:
                say(f" {_DIM}(no mutants){_RESET}")

    elapsed = (time.monotonic() - start) * 1000

    return {
        "total_killed": total_killed,
        "total_mutants": total_mutants,
        # KNOWABILITY §10's two equivalence classes, apart (B-classes): the PROVEN count, which
        # `kill_pct` excludes, and the candidates, which stay in its denominator.
        "total_equivalent": total_equivalent,
        "total_candidate_equivalent": total_candidates,
        "total_universe": total_universe,
        "total_dof": total_dof,
        "total_dof_covered": total_dof_covered,
        # Did the SELECTION reach every behavioral dimension? Under the DOF budget this is
        # the greedy bound being met — a statement about the engine, not about the suite.
        "dof_pct": rate_pct(total_dof_covered, total_dof),
        "total_dof_pinned": total_dof_pinned,
        # SPECIFICATION COMPLETENESS — the headline. What fraction of this codebase's
        # behavioral dimensions do its tests actually pin? The denominator comes from the
        # AST, so unlike a kill rate it means the same thing in every repo at every budget.
        # No dimension at all is `none_scored`, never 0 (B-classes).
        "spec_pct": rate_pct(total_dof_pinned, total_dof),
        # Kills of any kind (assertion, exception, crash) over the scored mutants less the
        # PROVEN equivalents: `rates.kill_rate`, the derivation the engine and the merge share.
        "kill_pct": kill_rate(total_killed, total_mutants, total_equivalent),
        "total_functions": total_functions,
        # Functions whose profile was cut: the budget ran out (it applies to each function,
        # despite the parameter's name), a worker could not be stopped, or the memory cap was
        # hit. Non-zero means ``kill_pct`` is a PARTIAL result.
        "total_truncated": total_truncated,
        # Which functions, and why (`truncation_cause`), so a refusal names the function and the
        # remedy instead of a count.
        "truncated_functions": truncated_functions,
        # Functions evaluated in full whose universe still holds a mutant with no verdict
        # (`unresolved_causes`): those mutants are missing from both sides of the ratio, so a
        # non-zero count means the number is not a completeness measurement either — but nothing
        # was cut, so it is reported apart from truncation, with its own remedy. A FUNCTION count:
        # a function holding two causes has an entry under each (W#51) and is counted once.
        "total_unresolved": len({u["function_key"] for u in unresolved_functions}),
        "unresolved_functions": unresolved_functions,
        # Mutants the HARNESS kept out of the kill rate (W#54): never built, installed or entered, or
        # refused as a nested measurement. Not a completeness refusal (the badge does not gate on it),
        # but never silent: counted per disposition and named per function beside the ratio.
        "total_harness_mutants": sum(e["count"] for e in harness_functions),
        "harness_mutants": _harness_totals(harness_functions),
        "total_harness": len({e["function_key"] for e in harness_functions}),
        "harness_functions": harness_functions,
        # Survivors no test ran against (item 4): unpinned because nothing in this process executes
        # the code, which is not the same finding as a suite that ran and missed.
        "unreached_functions": unreached_functions,
        # What bounded memory on this run (W#45), from each function's own `memory_standing`.
        "isolated": isolated,
        "memory_limit_mb": worker_mem_limit_mb or 0,
        "memory_standing": memory_rollup_standing(
            isolated, worker_mem_limit_mb or 0, memory_standings
        ),
        "memory_standings": {
            s: memory_standings.count(s) for s in sorted(set(memory_standings))
        },
        "passes": passes,
        "elapsed_ms": round(elapsed),
        # Progress lines this run could not write (W#52): its stream was closed or redirected under
        # it. The measurement is unaffected; the LOG is incomplete, and says so (`progress_gap_notice`).
        "progress_lines_dropped": dropped_progress,
        "per_file": per_file,
        "per_category": list(global_cats.values()),
        # Every surviving mutant, located. The report's only per-mutant detail: what a
        # consumer needs to ANNOTATE the gap rather than just score it.
        "survivors": survivors,
    }
