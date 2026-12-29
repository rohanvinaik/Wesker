"""AST mutation engine — in-process mutant generation and evaluation.

Implements §6.4 dispatch table: category→AST-transform mapping.
Generates mutants by AST rewriting (no subprocess spawning), evaluates
them by running targeted tests in the same process against a sandboxed
namespace. Respects per-function time budgets.

References (in the Detective repository, github.com/rohanvinaik/Detective):
    §4.6, D4                                   docs/TEST_BASIS.md
    §18, Q3, Fork 1, Fork 2 (§11, Def. 11.10)  docs/theory/NEGATIVE_SPECIFICATION.md
"""

from __future__ import annotations

import ast
import contextlib
import copy
import difflib
import functools
import hashlib
import itertools
import math
import threading
import time
import types
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypeGuard

from .interrupt import (
    JoinedWorker,
    MeasurementRefused,
    abandoned_site,
    abandoned_standing,
    acquire_unstranded,
    bounded_join,
    claim_abandoned,
    mark_refusal,
    starter_chain,
)
from .isolation import (
    IsolatedMutantWorker,
    IsolatedRun,
    baseline_determinism,
    callable_shape_hazards,
    entry_disposition,
    execution_mode_standing,
    fast_mode_standing,
    mutant_verdict,
    quarantined_output,
    run_baseline_traced_isolated,
    scope_fast_mode_standing,
    should_recycle,
)
from .line_coverage import admissible_coverage as _admissible_coverage
from .line_coverage import arcs_from_trace as _arcs_from_trace
from .line_coverage import coverage_from_trace as _coverage_from_trace
from .line_coverage import executable_lines as _executable_lines
from .line_coverage import trace_line_coverage as _trace_line_coverage
from .line_coverage import trace_suite as _trace_suite
from .memory_guard import (
    bounded_address_space,
    inprocess_cap_mb,
    memory_enforcement_standing,
)
from .memory_guard import over_budget as _over_budget
from .memory_guard import reclaim as _reclaim
from .memory_guard import resolve_budget as _resolve_budget
from .memory_guard import run_baseline_bytes as _mem_baseline
from .mu_minus import (
    GENERATOR_MATERIALIZE_CAP,
    YIELD_MODES,
    begin_test,
    form_b,
    operator_of,
)
from .rates import kill_rate, rate_pct, survivor_class
from .subsumption import distinct_obligations as _distinct_obligations
from .subsumption import redundancy_groups, static_subsumption
from .swap_plan import SWAP_PAIR_BUDGET, swap_label, swap_plan
from .tce import (
    WARRANT_BOUNDARY_PROBE,
    WARRANT_BYTECODE,
    WARRANT_FORM_B_PROBE,
    equivalence_class,
    nodes_equivalent,
)
from .trace_evidence import TraceEvidence, baseline_outcome, build_trace_ledger
from .write_authority import (
    WRITE_OUTSIDE_AUTHORITY,
    SpeculativeEffectRefused,
    WriteOutsideAuthority,
    contain_speculation,
    contain_writes,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


# The default per-test TRACE budget, in seconds. A backstop, NOT a target: it is generous enough
# that no honest test should ever meet it (the untraced per-test timeout beside it is 5s, and
# tracing costs a callback per executed line), so meeting it is evidence of the pathological case
# — a test whose traced cost is effectively unbounded. Bounded by DEFAULT because the failure it
# replaces is a SILENT HANG with no output and no diagnosis, which reads as a broken tool rather
# than a slow test; a cut is always reported by name, so the loud-and-wrong outcome is preferred
# to the quiet-and-wrong one. Pass None to opt out and restore the historical unbounded pass.
DEFAULT_TRACE_BUDGET_S = 50.0

# The default budget for the WHOLE traced baseline pass. Independent of the per-test cap above,
# because they bound different things and neither implies the other: a per-test cap × N tests is
# still N× unbounded, and on a 2000-test suite the 50s cap alone permits a day of tracing. The
# tests it did not reach are reported by name, so a partial baseline is never mistaken for a
# complete one. Pass None for the historical unbounded pass.
#
# WAS 300s, on the reasoning that five minutes is "this project's own stated intolerable case (the
# whole-file audit that ran 5 min with zero output)". That premise has since been retired by the
# thing that fixed it: `trace_progress` now reports this pass from its first test (see
# `ci.run_with_live_suite`), so outrunning five minutes is a VISIBLE slow measurement, not a
# dead-looking tool. The budget was sized to a silence that no longer exists.
#
# What the old number cost, measured on Regenesis (240 scoped tests, 3.06s/test, 734.8s to trace
# in full): the 300s cap cut 152 tests, whose line coverage is then under-counted, so no test could
# be credited with the kills it actually makes — `greedy_coverage` reported 0 of 45 behaviours
# pinned where the truth is 22. Not a slower answer: a confidently wrong one, in the direction that
# invites `converge` to write tests for behaviour the suite already pins. Undersizing this is
# silent and wrong; oversizing it is loud and slow. Prefer loud.
#
# 1800s is read off that measurement (~2.4x), not picked: the order of magnitude a genuine suite
# needs, while still bounding the pathological case this exists for. The per-test cap above is
# deliberately NOT raised with it — on the same measurement, (50,300) and (∞,300) cut an identical
# 152 tests, so the per-test bound was never the binding constraint and there is no evidence to
# change it. Raise a default the evidence indicts; leave the rest alone.
#
# NOTE THE UNITS, because they decide how to read that 734.8s: these budgets are WALL-CLOCK
# (`time.monotonic`, see `line_coverage.trace_suite`) while the work is CPU-bound and single-core.
# So the wall-clock cost of the SAME suite rises with whatever else is running, and truncation is a
# property of the machine at that moment, not of the suite. That cuts one way for sizing: 734.8s
# was measured on a CONTENDED box (test suites running alongside it), which makes it the
# conservative sample and the right one to size against — a number taken on an idle machine would
# under-size the budget for precisely the loaded runs that need the headroom. It also means no
# budget can be "correct": a busy enough box cuts at any finite value. The bound is here to stop a
# pathological hang, not to certify a measurement; when the answer must be exact, pass 0.
DEFAULT_TRACE_SESSION_BUDGET_S = 1800.0

# How long to let an ABANDONED test thread unwind, while its stdout/stderr are still redirected.
# An abandoned frame runs its `finally`/`__exit__` blocks on the way out, so a test (or any
# library it called) that entered its own `redirect_stdout` reinstalls what IT captured — our
# StringIO. Landing after we restore, that replaces the process's real `sys.stdout` with a dead
# buffer and every later write is discarded in silence. Waiting here keeps the unwind inside our
# own redirect, so our restoration is the last writer. Deliberately short: a courtesy window on a
# thread already declared a timeout, not a second timeout — the verdict is decided either way, and
# a thread outliving it is no worse off than before this wait existed. See `_run_test_with_timeout`.
_ABANDON_UNWIND_S = 0.25


class MutationCategory(str, Enum):
    """Semantic mutation category (§6.4 dispatch table)."""

    VALUE = "VALUE"
    SWAP = "SWAP"
    STATE = "STATE"
    BOUNDARY = "BOUNDARY"
    TYPE = "TYPE"
    ARITHMETIC = "ARITHMETIC"
    LOGICAL = "LOGICAL"
    STMT = "STMT"
    # Exception behavior: raised type, handler swallowing, handler widening. Carries
    # three orthogonal sub-modes (see _ExceptionMutator) counted against their own
    # target sets, the same shape STATE uses.
    EXCEPTION = "EXCEPTION"
    # Reference identity: does this expression use the CORRECT available value
    # (issue #10)? Two sub-modes (return_sub / name_sub, see _DataflowMutator) —
    # the wrong-reference fault class that preserves every operator and
    # control-flow shape, and the signature fault family of extraction
    # refactors (wrong helper input, wrong live-out).
    DATAFLOW = "DATAFLOW"
    # Output-space perturbation — μ⁻, negative specification (σ(P, μ ∪ μ⁻)). Perturbs the
    # RETURN VALUE and re-runs the covering tests: all-green means that output dimension is
    # unpinned (a NEGATIVE degree of freedom), the polarity of a surviving mutant. Form A
    # (return-site rewrite, _OutputMutator) carries three ALWAYS-APPLICABLE sub-modes — the
    # independence pair (→const, →identity) plus →none — that cannot mis-apply on any value;
    # the type-conditional family (→negate/→empty/→NaN/…) and its UNDEFINED disposition are
    # Fork 2 / Form B. NOT in the DEFAULT one-sign policy: enabled only under the two-sign
    # policy, see policy.mutation_policy(two_sign=True) and filter_categories(two_sign=True).
    OUTPUT = "OUTPUT"


@dataclass
class Mutant:
    """A single AST-level mutation."""

    category: MutationCategory
    original_node: ast.AST
    mutated_node: ast.AST
    description: str
    location: int = 0
    mutant_id: str = ""
    # The positional target index within its (category, sub-mode) — the engine's internal
    # selection ordinal. ``mutant_id`` is content-addressed (invocation-stable); this stays
    # positional for greedy-selection bookkeeping and order/coverage assertions.
    target_index: int = -1
    # Absolute source line the mutation changed (from the mutator's fire site). The exact
    # line a test must EXECUTE to observe this mutant — the key to test-impact scoping.
    # None when the mutator could not report it (falls back to running the full suite).
    mutated_line: int | None = None
    # The behavioral dimension this mutant pins (``VALUE:int``, ``ARITHMETIC:Add``, …) —
    # the cover set of the greedy selection, which is a SINGLETON. Carried so a run can
    # report DOF coverage exactly (distinct dimensions reached / this function's DOF)
    # instead of inferring it from the selection. "" when unrecorded (greedy=False).
    dimension: str = ""
    # μ⁻ Form B (the non-return codomain): a RUNTIME wrapper of the original —
    # ``original -> perturbed callable`` — instead of a compiled AST mutant. When set,
    # ``evaluate_mutant`` builds the mutant object by CALLING this on the original rather than
    # compiling ``mutated_node`` (which is a per-mode synthetic marker here, carried only so the
    # content-addressed id stays distinct). Excluded from eq/repr: engine-internal state, never part
    # of the mutant's identity or its serialized shape.
    wrapper_factory: Callable[..., Any] | None = field(
        default=None, compare=False, repr=False
    )
    # The μ⁻ sign (slice 1, Task W): the catalog operator that realizes this mutant's sub-mode, and the
    # raw sub-mode itself. "" for every μ⁺ mutant. Appended last: construction is by keyword, and a field
    # inserted mid-list would shift any positional construction.
    operator: str = ""
    mode: str = ""

    @property
    def polarity(self) -> str:
        """``negative`` for a μ⁻ (OUTPUT) mutant, ``positive`` otherwise. A property, not a field: a field
        would need every μ⁺ generator to set it."""
        return "negative" if self.category == MutationCategory.OUTPUT else "positive"


@dataclass
class MutantResult:
    """Result of evaluating a single mutant against tests."""

    mutant: Mutant
    killed: bool = False
    # A kill reason ("assertion" | "exception" | "crash") when `killed`; otherwise the unscored
    # outcome that ended the observation ("diverged" | "undetermined"), never a kill.
    killed_by: str | None = None
    test_name: str | None = None  # first killing test (first-killer mode)
    elapsed_ms: float = 0.0
    equivalent: bool = False
    killed_by_tests: list[str] = field(default_factory=list)
    # --- the per-test kill relation of ONE mutant (full-matrix scan; Detective #145) -------------------
    # Set only when every test in the mutant's scope was asked to run against it (`record_all_killers`).
    # `killer_reasons` maps each test that killed it to THAT test's own reason (assertion / exception /
    # crash); `killed_by` / `test_name` / `killed` are what they are without the scan, never recomputed
    # from it. `unresolved_tests` are tests whose cell the scan could not settle (a loop budget, a wall,
    # a refused measurement): neither a kill nor a pass. `killer_scan` says what the scan covered, by
    # `killer_scan_standing`: "" when not asked, else "complete" / "cut" / "unresolved".
    killer_reasons: dict[str, str] = field(default_factory=dict)
    unresolved_tests: list[str] = field(default_factory=list)
    killer_scan: str = ""
    # False when a timed-out worker could not be stopped — blocked outside the interpreter
    # (subprocess/socket/C-extension), where the async-exception injection cannot land (#14). The
    # observation is `undetermined`, never a kill, and the measurement is UNCONTAINED: the runaway may
    # still be executing and mutating shared state, so a profile that contains it is not gateable.
    contained: bool = True  # all killers (full-matrix mode)
    # WHICH test's timed-out worker could not be stopped, when `contained` is False: its id in the kill
    # vocabulary (`ci.callable_test_id`), so a refusal can name the test to bound or isolate. None when
    # every worker was stopped, or when no single test is known.
    uncontained_test: str | None = None
    # --- execution phases (issue #18) -------------------------------------------------------
    # `killed` alone cannot say WHY. A mutant Wesker failed to build, and one a green suite
    # genuinely failed to detect, are different facts about different things — the first is a
    # fact about the harness — and both used to arrive here as `killed=True, killed_by="crash"`.
    #
    # Defaults are chosen so every EXISTING construction site keeps exactly today's meaning:
    # reaching one of them means the mutant was built and the tests ran, which is
    # `constructed=True, installed=True`. Only the construction-failure paths set them False.
    constructed: bool = True
    installed: bool = True
    # None = NOT OBSERVED, which is not the same as False. Until entry is instrumented the
    # engine has no evidence either way, and inventing `not_entered` here would withhold real
    # kills — the one direction this repo's conservatism rule forbids (over-approximate only
    # where that withholds a mutation dimension, never fabricate one). A False here is a
    # positive observation that the test never called the mutant.
    entered: bool | None = None
    # HOW an equivalence was established, "" when none was (issue #24). `equivalent` alone
    # cannot say whether the engine PROVED it or merely failed to refute it, and those are
    # different claims: boundary-probe agreement means no input Wesker tried distinguished the
    # two, while bytecode identity means none exists. Sharing one flag would promote
    # `candidate-equivalent — UNPROVEN` to `equivalent` by assertion, which is precisely the
    # move this tool refuses everywhere else.
    #
    # B-classes: set on EVERY equivalence (`tce.WARRANT_BYTECODE`, `WARRANT_BOUNDARY_PROBE`,
    # `WARRANT_FORM_B_PROBE`), serialized on the mutant's record, and read through
    # `tce.equivalence_class`. `equivalent` here means "an equivalence of either warrant"; every
    # serialized count and record spells the two classes apart (`CategoryResult.equivalent` is the
    # proven count, `candidate_equivalent` the candidates).
    equivalence_warrant: str = ""
    # --- a refused nested measurement (#28) ---------------------------------------------------
    # Non-empty when a test this verdict needed could not be measured HERE: the test runs the
    # engine, and inside this held evaluation its nested measurement was refused before it could
    # wait for the lock this evaluation holds (`_refuse_nested_measurement`). The value is the
    # refusal's code ("nested_measurement"), `refused_test` the first such test in the kill
    # vocabulary. Set only on a result that is NOT a kill — a kill another test earned stands on
    # its own — so a refused mutant is neither killed nor survived, and `mutant_disposition` keeps
    # it out of the denominator under the refusal's own name.
    refusal: str = ""
    refused_test: str | None = None
    # The paths a `write_outside_authority` refusal prevented (Detective #105), at most three: where
    # the refused test, run against this mutant, tried to write outside its write authority.
    blocked_writes: list[str] = field(default_factory=list)
    # How many of the tests handed to `evaluate_mutant` STARTED, in order (#18): the tests that
    # ran are `test_functions[:tests_run]`. A cause named for `not_entered` is a claim about THOSE
    # tests, not the whole scope — the allowance can end the scan before a test that reaches the
    # function gets its turn, which is the measured `step_budget_verdict` shape. -1 = not recorded
    # (a construction site that ran no test loop, e.g. the isolated path's results).
    tests_run: int = -1


# THE `entered=None` RULE (#18), stated beside the dispositions it decides between. A mutant
# evaluated against NO tests — the normal state of Detective's synthesis path, where the tests do
# not exist yet — never reaches the entry probe, so `entered` is None: NOT OBSERVED, which is not
# `False`. Such a mutant is scored a plain survivor (`survived_after_entry`), exactly as before #18.
# Reading that silence as "installed but bypassed" would send every mutant of an untested function
# to `not_entered`, empty the denominator, and report a function with no tests at all as fully
# specified — a false COMPLETE, the one outcome this engine must never produce. `not_entered`
# therefore requires a POSITIVE observation: at least one test ran and the probe never fired. WHY
# it never fired is then named per mutant by `not_entered_cause`, from the tests that ran and what
# holds the original (`unscored_records`).
#
# Dispositions that belong in the mutation-score denominator. A mutant only measures the SUITE
# once it was built, installed, and entered; before that, an outcome measures the harness.
SCORED_DISPOSITIONS = ("killed_after_entry", "survived_after_entry")

# The mutant's `killed_by` AND its disposition when the isolated worker's address-space cap stopped it
# (W#45): an outcome with no verdict, like `diverged`/`undetermined`, named, never a kill or a survivor.
MEMORY_CUT = "memory_cut"

# The `killed_by` values that end an observation WITHOUT a verdict: not a kill, not a survivor, and so
# never probed for equivalence (an equivalence claim is a claim about a verdict). One tuple, read by
# every loop that routes a result, so a new no-verdict outcome cannot be missed by one of them.
NO_VERDICT_KILLED_BY = ("diverged", "undetermined", "timeout", MEMORY_CUT)
# …and the dispositions those become (`timeout` is spelled `undetermined` there).
NO_VERDICT_DISPOSITIONS = ("diverged", "undetermined", MEMORY_CUT)


def mutant_disposition(
    constructed: bool,
    installed: bool,
    entered: bool | None,
    contained: bool,
    killed: bool,
    refusal: str = "",
    killed_by: str | None = None,
) -> str:
    """What a mutant's outcome is EVIDENCE OF (issue #18).

    `killed` answers "did something go wrong", not "did the suite detect the change", and the
    two diverged silently. A mutant whose construction raised returned `killed=True,
    killed_by="crash"` — a fact about Wesker's compile step scored as a fact about the user's
    tests, straight into the adequacy numerator. `_preserve_descriptor_shape` records the same
    class of error from the other side (issue #25: a double-bound classmethod raised TypeError
    "which the runner reads as a spurious crash"), fixed there for one shape; this names the
    category so the next shape cannot repeat it.

    PRECEDENCE, earliest failed phase first — each answers a question the later ones presuppose:

    * ``harness_error``  — never built. Says nothing about any test.
    * ``not_installed``  — built, but no call site was rebound to it. A survivor here is a
      patch blind spot, not a specification gap; `_patch_module_qualified` skips any object
      without ``__code__``, so an `lru_cache`/`partial`-wrapped target lands here.
    * ``refusal`` itself, when one is set and nothing killed the mutant — ``nested_measurement``
      (#28): a test the verdict needed runs the engine, and inside this held evaluation its nested
      measurement was refused rather than left to wait for itself; or ``write_outside_authority``
      (Detective #105): a test run against the mutant tried to write outside its write authority
      and the write was prevented, so the run's outcome is the guard's. Either way the test was
      never observed to pass or fail, so the mutant is neither killed nor survived.
      Ahead of ``not_entered`` because the refused test may have been the one to enter it.
    * ``diverged``       — an explicit deterministic step budget was exceeded (issue #27).
      Reported as its own named outcome, never a value kill.
    * ``undetermined``   — a wall clock bound fired before any kill was established (issue #27).
      Liveness boundary only, never a kill.
    * ``memory_cut``     — the isolated worker's address-space cap stopped it (W#45). Not a value
      failure of the suite: a stop by a budget proves nothing about the value, so the mutant is
      neither killed nor survived. Beside ``diverged`` and ``undetermined``, and for the same reason:
      the cap stopped it, so nothing is left running (it is not a ``cut``).
    * ``not_entered``    — installed, but the test never called it. The classic decorator and
      registry capture: the namespace holds the mutant while the caller holds the original.
    * ``cut``          — ran, but the measurement is truncated or uncontained, so its outcome
      is not evidence either way (the #14 boundary).
    * ``killed_after_entry`` / ``survived_after_entry`` — the only two that measure the SUITE,
      and the only two :data:`SCORED_DISPOSITIONS` admits to the denominator.

    ``entered=None`` means NOT OBSERVED and falls through to the scored pair, preserving the
    pre-#18 verdict exactly. It is deliberately not treated as ``not_entered``: that would
    withhold real kills on evidence the engine does not have.
    """
    if not constructed:
        return "harness_error"
    if not installed:
        return "not_installed"
    if refusal and not killed:
        return refusal
    if killed_by == "diverged":
        return "diverged"
    if killed_by in ("undetermined", "timeout"):
        return "undetermined"
    if killed_by == MEMORY_CUT:
        return MEMORY_CUT
    if entered is False:
        return "not_entered"
    if not contained:
        return "cut"
    return "killed_after_entry" if killed else "survived_after_entry"


def survivor_reach(tests_run: int) -> str:
    """Whether any test RAN against a surviving mutant (W#29/item 4, pure — pinned).

    A survivor is read as "the suite did not detect this", and that is only a claim about the suite when a
    test was run against the mutant. The in-process evaluation runs the tests whose baseline trace reached
    the mutated line; a function that no in-process test executes (no test at all, or tests that reach it
    only through a subprocess, like `_isolated_worker.py`'s) is evaluated against NONE, and its mutants
    were scored `survived_after_entry` with nothing in the record to tell them from the ones a suite
    really failed to detect. Not `not_entered`: that needs a positive observation that a test ran and
    never called the mutant (see `THE entered=None RULE`), and an untested function must never read as
    fully specified. So the survivor stays a survivor and says what it is.

      "no_test_ran"   ``tests_run == 0``: nothing was run against this mutant; its survival is not a
                      finding about any test
      "tests_ran"     at least one test started against it: the survival is a finding about the suite
      "not_recorded"  ``tests_run < 0``: the construction site ran no test loop (the isolated path), so
                      nothing is claimed either way
    """
    if tests_run == 0:
        return "no_test_ran"
    return "tests_ran" if tests_run > 0 else "not_recorded"


def baseline_reach(
    ran: list[str], line_coverage: dict[str, list[int]], truncated: list[str]
) -> str:
    """Whether the tests that RAN against a mutant reached its function on the unmutated baseline.

    (#18, pure — pinned) The first of the two facts `not_entered_cause` decides from. ``ran`` is the
    TestIds that actually started against the mutant (`MutantResult.tests_run` — the allowance can
    end the scan before a test that reaches the function gets its turn), ``line_coverage`` the
    baseline's per-TestId lines of this function (an entry per TRACED test, empty when it reached
    none), ``truncated`` the TestIds whose trace was cut.

      reached   -- at least one of them executed a line of the function on the original. A cut
                   trace's lines are real lines, so a truncated test can establish this.
      unreached -- every one of them was traced IN FULL and none executed any line of it: nothing
                   called the function by any route, so no holder can explain the silence.
      unknown   -- none reached it, and at least one was never traced or its trace was cut. Absence
                   of a line nobody recorded is not evidence.

    An empty ``ran`` is ``unknown``: "every test that ran" over no tests is vacuously true, and
    vacuous truth is exactly the false "no test reaches it" this exists to stop.
    """
    if not ran:
        return "unknown"
    complete = True
    for test_id in ran:
        lines = line_coverage.get(test_id)
        if lines:
            return "reached"
        if lines is None or test_id in truncated:
            complete = False
    return "unreached" if complete else "unknown"


def not_entered_cause(reach: str, holders: list[str]) -> str:
    """WHY an installed mutant was never entered, named where it can be decided (#18, pure — pinned).

    `not_entered` used to carry ONE sentence whatever the cause — "the namespace holds the mutant
    while the caller holds the original (the decorator/registry capture)" — and in the field the
    named mechanism was absent: plain functions with no decorator, whose mutants ran against tests
    that never reached them (Detective #77). An operator told to "route a test through the patched
    name" for a function no test calls has no next step, and one told it about a registry that does
    not exist repairs nothing. So the cause is DECIDED, from two observed facts:

    ``reach`` is `baseline_reach`'s answer for the tests that ran; ``holders`` the kinds of
    module-level reference to the original that the install does not rebind (`_original_holders`:
    ``"wrapper"``, ``"captured"``, ``"alias"``).

      not_reached          -- reach is ``unreached``: nothing called the function by any route, so
                              no holder explains anything. Route a test to it.
      decorator_wrapper    -- a wrapper bound in a module calls the original from inside; callers
                              through it run the original whatever the namespace holds.
      captured_at_import   -- a module-level constant or registry holds the original (a container
                              element, an object's or class's field, a default, a partial).
      pre_bound_reference  -- a module binds the original under another name (``from m import fn
                              as alias``); the install rebinds by NAME.
      holder_not_found     -- the tests reached the function, yet no module-level holder was found:
                              the reference lives where the bounded scan does not look.
      no_reach_data        -- no holder, and no complete trace to say whether the tests reached it.

    A holder is named even when reach is ``unknown``: it is a fact about the process whatever the
    trace says. Among several, the wrapper is first — it is what EVERY caller through the module
    attribute gets — then the captured copy, then the alias.
    """
    if reach == "unreached":
        return "not_reached"
    if "wrapper" in holders:
        return "decorator_wrapper"
    if "captured" in holders:
        return "captured_at_import"
    if "alias" in holders:
        return "pre_bound_reference"
    if reach == "reached":
        return "holder_not_found"
    return "no_reach_data"


def merge_unscored(counts: list[dict[str, int]]) -> tuple[int, dict[str, int]]:
    """Fold per-category unscored breakdowns into one ``(total, by_reason)`` pair (#18).

    The TOTAL IS DERIVED FROM THE BREAKDOWN, never summed alongside it. Reported separately
    the two can disagree, and a payload whose own numbers do not reconcile is worse than one
    that omits them — a reader who checks is told the report is wrong, and one who does not is
    told a number nobody computed. This is the same partition discipline the audit accounting
    already runs on: name the parts, derive the total, so the identity cannot be violated by
    an update that touches one and forgets the other.

    Shared by both :meth:`SamplingResult.to_dict` and :meth:`ProfilingResult.to_dict` because
    the repo treats a second implementation of one fact as a defect class rather than a style
    question — the two results are read by the same consumers and must not answer differently.

    Zero-valued reasons are dropped: a reason that never fired is not evidence of anything, and
    keeping it invites a reader to treat an empty bucket as a measured zero.
    """
    merged: dict[str, int] = {}
    for one in counts:
        for reason, n in one.items():
            if n:
                merged[reason] = merged.get(reason, 0) + n
    return sum(merged.values()), merged


@dataclass
class CategoryResult:
    """Aggregated results for one mutation category."""

    category: MutationCategory
    total: int = 0
    killed: int = 0
    survived: int = 0
    killed_by_assertion: int = 0
    killed_by_exception: int = 0
    killed_by_crash: int = 0
    # PROVEN equivalents only (B-classes): survivors whose bytecode is identical to the
    # original's (`tce.equivalence_class` == "proven_equivalent"). The kill rate excludes these and
    # nothing else. Both equivalence counts are inside `survived`.
    equivalent: int = 0
    # Candidate-equivalents (B-classes): survivors a probe found no difference for. Unresolved, so
    # they stay in the kill rate's denominator, counted as not killed (KNOWABILITY §10).
    candidate_equivalent: int = 0
    # Mutants whose outcome measured the HARNESS, not the suite (issue #18): never built,
    # never installed at any call site, never entered by the test, or cut mid-measurement.
    # Deliberately OUTSIDE `total`, which is the denominator: a mutant Wesker could not build
    # is not a behaviour the tests failed to pin, and counting it either way is a claim about
    # the suite that no measurement supports. Reported so the omission is visible — a silently
    # smaller denominator is the same lie in the other direction.
    unscored: int = 0
    unscored_by: dict[str, int] = field(default_factory=dict)

    @property
    def survival_rate(self) -> float:
        return self.survived / self.total if self.total > 0 else 0.0

    @property
    def value_killed(self) -> int:
        """Mutants whose VALUE behavior is pinned. An assertion kill qualifies, and so does
        an EXCEPTION kill: a test that says ``pytest.raises(ValueError)`` has stated what the
        function does on that input as precisely as ``== 3`` states it elsewhere. Raising IS
        the return behaviour of an error path.

        Only a crash is excluded, and for the original reason: it proves the code RAN,
        not WHAT it did. Counting a declared failure among them read a pin as a gap — and since
        an error path can be pinned ONLY this way, it made every input-validating function
        permanently unspecifiable rather than merely unspecified."""
        return self.killed_by_assertion + self.killed_by_exception

    @property
    def value_survived(self) -> int:
        """Value-unspecified DOF: survivors PLUS crash kills. For specification
        these are equivalent — neither pins the return value."""
        return self.survived + self.killed_by_crash


@dataclass
class SamplingResult:
    """Result of inline mutation sampling for a function."""

    function_key: str = ""
    categories_tested: int = 0
    total_mutants: int = 0
    total_killed: int = 0
    total_survived: int = 0
    survival_rate: float = 0.0
    coverage_depth: str = "sampled"
    per_category: list[CategoryResult] = field(default_factory=list)
    budget_exhausted: bool = False
    elapsed_ms: float = 0.0
    # PROVEN equivalents, and candidates apart (B-classes; see `CategoryResult.equivalent`).
    total_equivalent: int = 0
    total_candidate_equivalent: int = 0
    universe_size: int = 0

    def to_dict(self) -> dict:
        # See `ProfilingResult.to_dict` for why this is emitted unconditionally. Sampling needs
        # it at least as much: it already reports a PARTIAL universe, so a second, unexplained
        # reason for the denominator to shrink is indistinguishable from the sampling itself.
        unscored, unscored_by = merge_unscored(
            [cr.unscored_by for cr in self.per_category]
        )
        return {
            "function_key": self.function_key,
            "categories_tested": self.categories_tested,
            "total_mutants": self.total_mutants,
            "total_killed": self.total_killed,
            "total_survived": self.total_survived,
            "total_equivalent": self.total_equivalent,
            "total_candidate_equivalent": self.total_candidate_equivalent,
            "unscored": unscored,
            "unscored_by": unscored_by,
            "universe_size": self.universe_size,
            "survival_rate": round(self.survival_rate, 3),
            # The one derivation (`rates.kill_rate`): only PROVEN equivalents leave the
            # denominator, and an empty one is `none_scored`, never 100.
            "effective_kill_pct": kill_rate(
                self.total_killed, self.total_mutants, self.total_equivalent
            ),
            "coverage_depth": self.coverage_depth,
            "budget_exhausted": self.budget_exhausted,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "per_category": [
                {
                    "category": cr.category.value,
                    "total": cr.total,
                    "killed": cr.killed,
                    "survived": cr.survived,
                    "equivalent": cr.equivalent,
                    "candidate_equivalent": cr.candidate_equivalent,
                    "unscored": cr.unscored,
                    "survival_rate": round(cr.survival_rate, 3),
                }
                for cr in self.per_category
            ],
        }


@dataclass
class ProfilingResult:
    """Result of exhaustive mutation profiling for a function."""

    function_key: str = ""
    categories_tested: int = 0
    total_mutants: int = 0
    total_killed: int = 0
    total_survived: int = 0
    survival_rate: float = 0.0
    coverage_depth: str = "profiled"
    #: Which execution mode measured this result (#19): "in_process" (default) or "isolated". The
    #: isolated worker's containment is a real SIGKILL guarantee; the in-process path can only ASK a
    #: runaway thread to stop. `execution_mode_standing` maps this + containment to a gateability tier
    #: (Detective #60 consumes it). Defaults "in_process" so every existing construction keeps meaning.
    execution_mode: str = "in_process"
    #: The fast-mode SHAPE standing over this function's covering tests (#19): "hermetic" when every
    #: in_process-measured test is containable, "refuse_<hazard>" naming the first that is not, or
    #: "n/a" under the isolated mode (a whole process is killable, so shape is irrelevant). A
    #: "refuse_*" here is why an in_process result is not gateable — the NAMED refusal the issue asks
    #: for. Default "n/a" leaves every existing construction (and the isolated path) unaffected.
    fast_mode: str = "n/a"
    #: Preserved shape hazard records when fast_mode refuses (hazard, test_id, mode, provenance) (W#19).
    shape_hazards: tuple[dict[str, Any], ...] = ()
    #: The memory-budget standing over the isolated workers (W#21): "cut" when a mutant hit the
    #: worker's address-space cap (that mutant is non-gateable), else "enforced" / "telemetry_only"
    #: — the HONEST capability, never claiming a guarantee an unaccepting platform did not keep — or
    #: "n/a" on the in_process path. Default "n/a" leaves every existing construction unaffected.
    memory_standing: str = "n/a"
    #: The repeated-fresh-baseline determinism standing (#19): "deterministic" when two fresh isolated
    #: baseline runs agreed on outcome AND covered lines, "nondeterministic" when they disagreed (→
    #: not gateable), or "unchecked" (the default) when the opt-in `check_determinism` run did not
    #: happen. An unrepeatable baseline cannot ground a gateable verdict.
    determinism: str = "unchecked"
    is_gateable: bool = True
    # Module names the LIVE collection resolved to more than one file (#58). Non-empty means
    # the measurement may be perfectly counted and still be about the wrong copy of the code,
    # so `is_gateable` is False and the reason is nameable rather than a bare refusal.
    collection_conflicts: tuple[str, ...] = ()
    # The runner's OWN node-ID proof basis (#58): each collected item as (node_id, content digest),
    # from the manifest THIS live session captured (admissible per `manifest_admissibility`). A
    # certificate freezes the exact items pytest selected — addressed as pytest addresses them —
    # instead of a file set Detective re-derives from the kill matrix (which omits a line/arc-only
    # owner) by reading config a second way. Empty when the collection was inadmissible/unobserved
    # (e.g. a profile run OUTSIDE a live session); non-empty when the session CONFIRMED its identity.
    proof_basis: tuple[tuple[str, str], ...] = ()
    per_category: list[CategoryResult] = field(default_factory=list)
    kill_matrix: dict[str, list[str]] = field(default_factory=dict)
    #: Statically subsumed mutants (slice 3, Task W): mutant id -> the structural reason it creates no
    #: independent distinction, decided from the function's AST before anything runs. Carried whole. It
    #: never shrinks total_mutants, universe_size, COMPLETE or survivor_records.
    static_subsumed: dict[str, str] = field(default_factory=dict)
    #: THE PER-TEST KILL RELATION (Detective #145): ``mutant description -> {test id: that test's own
    #: kill reason}`` for every scored killed mutant, EVERY test that kills it and not only the first.
    #: `kill_matrix` credits each mutant to the first covering test that killed it, which is a fact
    #: about execution order; this is a fact about the suite. Measured only when a caller asks for it
    #: (``run_function_profiling(full_matrix=True)``), because it runs tests a first-killer run skips;
    #: `kill_relation_standing` says whether it was asked for and whether it is whole, and an empty
    #: dict is a claim ("nothing killed") ONLY under the standing "complete".
    kill_relation: dict[str, dict[str, str]] = field(default_factory=dict)
    #: "not_requested" (the default: no relation was measured), "complete", or the named reason it is
    #: not whole (`kill_relation_standing`): "run_cut", "scan_incomplete", "row_missing".
    kill_relation_standing: str = "not_requested"
    # The PROOF view of `line_coverage` (issue #17): the same map with the entries whose owner
    # cannot discharge an obligation removed — baseline-failing, truncated, or uncontained.
    #
    # A SECOND FIELD rather than a redefinition of `line_coverage`, on purpose. That field is
    # what Detective judges line completeness from, and narrowing it here would make every
    # consumer report more gaps the moment this engine updated — a behaviour change arriving
    # ahead of the change that handles it (Detective #59). `line_coverage` stays the OBSERVED
    # reach, which is also what `_build_test_scope` correctly scopes on: routing wants a test
    # that reaches the line even when it cannot prove anything about it.
    admissible_line_coverage: dict[str, list[int]] = field(default_factory=dict)
    # The per-TestId outcome-qualified baseline ledger (#17): the typed source the two coverage
    # views above derive from, WITHOUT loss through early unioning. Each entry names the item's
    # typed baseline outcome (passed/failed/skipped/xfailed/error), whether its trace was truncated
    # or the measurement uncontained, whether its reach was fully observed, its branch edges (arcs,
    # on the session-baseline path), and whether it may therefore discharge a statement or arc
    # obligation. `observed_union` / `admissible_union` / `admissible_arc_union` are the named views
    # over it.
    trace_evidence: tuple[TraceEvidence, ...] = ()
    survivor_records: list[dict] = field(default_factory=list)
    killed_records: list[dict] = field(default_factory=list)
    # One record per mutant kept OUT of the denominator (#28): its identity, the disposition that
    # kept it out, and — where one is known — what to act on (`test`: the test whose nested
    # measurement was refused). `unscored_by` COUNTS these; a count cannot say which test to move
    # to the isolated worker, and a reader handed only the count has nothing to act on. A list of
    # plain dicts like the two record lists above, so a cached result round-trips unchanged.
    unscored_records: list[dict] = field(default_factory=list)
    budget_exhausted: bool = False
    elapsed_ms: float = 0.0
    # PROVEN equivalents only (B-classes): the one count the kill rate's denominator excludes.
    # The candidates, a probe's or Form B's, are counted apart and stay in the denominator.
    total_equivalent: int = 0
    total_candidate_equivalent: int = 0
    universe_size: int = 0
    # Tests whose TRACED baseline pass hit `trace_budget_s` and was CUT. Their line coverage is
    # under-counted, so this travels WITH the result: an unreported cut is indistinguishable from
    # "no test reaches this line", which turns a timing accident into a false completeness verdict
    # — the one thing a completeness tool must never do quietly.
    trace_truncated: list[str] = field(default_factory=list)
    # The test arguments that could NOT be handed to each evaluation as a fresh copy (#55), each
    # `"<test> :: <argument> (<standing>)"` with the standing `argument_copy_standing` gave (uncopyable /
    # uncomparable / identity_bearing). Every other argument is copied per evaluation; these stay shared,
    # so a mutant that writes into one alters what later evaluations receive. The original control is the
    # guard that remains for them. Absent means every argument was copied.
    shared_arguments: list[str] = field(default_factory=list)
    # What could not be stopped, named (`_containment_lost`): one entry per baseline test whose traced
    # run outlived `abandon`, then one per mutant whose timed-out test did. Empty when every worker was
    # stopped. `coverage_depth="cut"` says the measurement is invalid; this says what to bound or isolate.
    containment_lost: tuple[dict, ...] = ()
    # --- DOF coverage: the claim a bounded run can actually make ------------------
    # ``universe_size`` counts mutation TARGETS; these count the distinct behavioral
    # DIMENSIONS those targets pin. Because each target's cover set is a singleton,
    # the greedy round-robin covers min(picks, D) of D exactly — so dof_covered /
    # dof_total is a measured, exact coverage fraction, not an estimate or a bound.
    # It states which DIMENSIONS were reached, NOT that untested mutants would die:
    # two sites sharing a dimension are still distinct behaviors.
    dof_total: int = 0
    dof_covered: int = 0
    # THE SPECIFICATION METRIC — distinct dimensions whose mutant a test actually KILLED.
    #
    # ``dof_covered`` is a property of the SELECTION (did greedy reach every dimension), and
    # under the DOF budget it is ~always dof_total, because that is exactly the theorem. It
    # says nothing about the tests, and reporting it as "specification completeness" would
    # publish a number that is 100% on a repo with no working tests at all.
    #
    # ``dof_pinned`` is the property of the SUITE: of this function's behavioral dimensions,
    # how many does some test distinguish? Its denominator (``dof_total``) is derived from the
    # AST — a property of the code, identical on any machine at any budget — which is what
    # makes the ratio comparable ACROSS repos, unlike a kill rate whose denominator is however
    # many mutants a given run happened to sample.
    dof_pinned: int = 0
    # Second completeness axis, from a traced baseline pass over the unmutated
    # function: which target lines each test covers, and the executable-line
    # denominator. Empty when no baseline pass ran (backward-compatible).
    line_coverage: dict[str, list[int]] = field(default_factory=dict)
    executable_lines: list[int] = field(default_factory=list)
    # Tests whose assertion fails on the UNMUTATED function — broken/stale, surfaced
    # for a human (a wrong assertion or a real regression), never auto-removed.
    failing_tests: list[str] = field(default_factory=list)
    # How many test callables were discovered for this function. 0 means the kill
    # rate is 0% because there is NOTHING to kill with — a discovery/"write a test"
    # signal, not weak tests. -1 = not populated (older callers), so consumers can
    # tell "no tests" apart from "unknown". Prevents a silent, misleading 0%.
    tests_discovered: int = -1
    # Per-function routing census (#15): the exact partition that decided the target-first seed.
    # Counts only — TestIds remain in trace_evidence/proof_basis. Empty means routing was not used
    # (standalone/unscoped/older caller), never "all buckets were zero".
    test_routing: dict[str, int] = field(default_factory=dict)
    # The candidate-operator policy census (#22): what the policy did to EVERY category on this
    # target — generated, or withheld/not_applicable with a reason — so a reader can audit not just
    # how many mutants ran but why the absent ones are absent (a purity-suppressed STATE alternative
    # is a reviewable judgement, not a silent gap). Keyed by MutationCategory; empty on the converged
    # path and any construction that does not supply it. Serialized (enum -> str) in to_dict.
    operator_census: dict = field(default_factory=dict)

    # --- Value-specification view -------------------------------------------------
    # An assertion kill pins WHAT the function returns; a crash kill only proves
    # it RUNS. For SPECIFICATION only assertion kills count, so crash kills are
    # unspecified value-DOF. Derived (not stored) so they can never drift from the record
    # of record — any ProfilingResult, however constructed, reports the split correctly.

    @property
    def execution_standing(self) -> str:
        """The gateability tier this result earns from its execution mode (#19).

        `isolated` + a valid measurement -> "gateable"; `in_process` + valid -> "conditional"
        (the counts hold, but in-process containment is best-effort — increment 5's shape check is
        what will let it gate); an invalid measurement -> "cut". Derived, never stored, so it cannot
        drift from `execution_mode`/`is_gateable`; INFORMATIONAL — it does not change `is_gateable`,
        so no in-process certificate is downgraded before that shape check lands.
        """
        return execution_mode_standing(self.execution_mode, self.is_gateable)

    @property
    def empirical_redundancy_groups(self) -> list[list[str]]:
        """Killed mutants the CURRENT suite cannot tell apart, grouped (W#25).

        Two mutants killed by exactly the same tests are indistinguishable BY THIS SUITE, so a
        reader considering both is considering a distinction the evidence does not contain. This is a
        PRESENTATION view — a dynamic, suite-relative OBSERVATION, never a proof. It MUST NOT shrink
        the universe `COMPLETE (operator universe)` is claimed over: `total_mutants` / `total_killed`
        stay the full universe, and this only groups the OUTPUT. Derived, so it cannot drift.
        """
        return redundancy_groups(self.kill_matrix)

    @property
    def distinct_obligations(self) -> int:
        """How many ACTUALLY-DISTINCT behavioural obligations this run witnesses (W#25).

        Each group of mutually-redundant killed mutants counts once, and each true survivor is its
        own distinct gap (a survivor's empty killer set means "nothing detected this", never "these
        behave the same"). The honest, actionable number behind a large kill/survivor list —
        presentation only, and never a denominator a completeness claim rests on.

        Over the obligation universe (Task W): a statically subsumed mutant is not an obligation, so it
        leaves the count whether it was killed or survived. The kill matrix is keyed by description, so
        it is re-keyed by mutant id through the killed records that name each description; a description
        with no killed record cannot be proven subsumed and keeps its own key. Survivors are read from
        ``survivor_records``, which counts the same set as ``total_survived``.
        """
        id_of = {
            record["mutant"]: record["mutant_id"] for record in self.killed_records
        }
        kill_by_id = {
            id_of.get(description, description): killers
            for description, killers in self.kill_matrix.items()
        }
        return _distinct_obligations(
            kill_by_id,
            {record["mutant_id"] for record in self.survivor_records},
            set(self.static_subsumed),
        )

    @property
    def not_entered_causes(self) -> dict[str, int]:
        """How many `not_entered` mutants each named cause accounts for (#18).

        The per-cause view of ``unscored_by["not_entered"]``, DERIVED from `unscored_records` so the
        two cannot disagree — and derived rather than stored, so a cached result recomputes it. A
        record without a cause (a construction that did not classify) counts as ``unclassified``
        rather than vanishing from the total.
        """
        causes: dict[str, int] = {}
        for record in self.unscored_records:
            if record.get("disposition") == "not_entered":
                cause = str(record.get("cause") or "unclassified")
                causes[cause] = causes.get(cause, 0) + 1
        return causes

    @property
    def value_killed(self) -> int:
        """Mutants whose return value is pinned: assertion and exception kills, never a crash.

        One derivation (`CategoryResult.value_killed`), summed. Not `kill_pct`'s numerator, which
        counts crash kills too, and not `dof_pinned`, which counts dimensions an assertion pinned.
        """
        return sum(cr.value_killed for cr in self.per_category)

    @property
    def value_survived(self) -> int:
        """Value-unspecified DOF: true survivors PLUS crash kills."""
        return sum(cr.value_survived for cr in self.per_category)

    @property
    def value_survivor_records(self) -> list[dict]:
        """Survivor-shaped record for every value-unspecified mutant — the true survivors
        plus each crash kill (reshaped from ``killed_records``, carrying its diff)
        so a value-distinguishing witness can be sought for behavior the tests only ran.

        Carries ``mutated_line``, ``dimension`` and ``change`` through from the kill record.
        They are what let a consumer report the gap AT the line it lives on and name the
        behavior nobody pinned — a SARIF result or an editor annotation rather than a count.
        Without them a crash-kill survivor arrives as `line None` with a blank dimension: a
        warning that cannot be located, attached to a file, which is worse than silence.

        Every record carries its KNOWABILITY §10 class as ``survivor_class`` (B-classes,
        `rates.survivor_class`): ``survived``, ``candidate_equivalent``, ``proven_equivalent`` or
        ``crash_class``. Nothing is dropped, so a partition summed over these records still
        reconciles with ``total_mutants``; a renderer filters by the class instead, so a crash kill
        or a proven equivalent is never published as "no test distinguishes".
        """
        crash_survivors = [
            {
                "mutant_id": r.get("mutant_id"),
                "mutant": r.get("mutant"),
                "category": r.get("category"),
                "mutated_line": r.get("mutated_line"),
                "polarity": r.get("polarity"),
                "operator": r.get("operator"),
                "mode": r.get("mode"),
                "dimension": r.get("dimension"),
                "change": r.get("change", ""),
                "diff_summary": r.get("diff_summary", ""),
                "killed_by": r.get("killed_by"),
                "elapsed_ms": r.get("elapsed_ms", 0.0),
            }
            for r in self.killed_records
            if r.get("killed_by") not in ("assertion", "exception")
        ]
        return [
            {
                **r,
                "survivor_class": survivor_class(
                    str(r.get("killed_by") or ""),
                    str(r.get("equivalence_warrant") or ""),
                    bool(r.get("equivalent")),
                ),
            }
            for r in (*self.survivor_records, *crash_survivors)
        ]

    @property
    def observed_union(self) -> set[int]:
        """Every line ANY test executed — conservative routing/diagnostic reach (#17).

        The union that used to close the line ledger; kept as a NAMED view so a consumer that
        wants observed reach (routing) asks for it explicitly and never gets it where proof is
        meant.
        """
        return {ln for ev in self.trace_evidence for ln in ev.lines}

    @property
    def admissible_union(self) -> set[int]:
        """Every line an ADMISSIBLE observation executed — the lines proof may rest on (#17).

        Baseline-green, contained, non-truncated owners only. This is the union a certificate's
        line ledger may close on; the failing-only counterexample leaves the false-branch line
        OUT of it, which is the whole point.
        """
        return {ln for ev in self.trace_evidence if ev.admissible for ln in ev.lines}

    @property
    def admissible_arc_union(self) -> set[tuple[int, int]]:
        """Every branch edge an ADMISSIBLE observation executed — arc obligations proof may rest on (#17).

        Empty unless the trace was run with arc capture. Distinguishes the two sides of a
        conditional that :attr:`admissible_union` (statements) collapses: a suite that reaches a
        line by only ONE of its incoming edges is line-complete but arc-incomplete, and this is the
        view that shows it.
        """
        return {arc for ev in self.trace_evidence if ev.admissible for arc in ev.arcs}

    def to_dict(self) -> dict:
        # Mutants whose outcome measured the HARNESS, not the suite (#18) — never built, never
        # installed, never entered. `total_mutants` excludes them, so EMITTING THIS IS PART OF
        # THE CONTRACT, including as 0: without it a consumer sees `universe_size` exceed
        # `total_mutants`, and `effective_kill_pct` computed over a base that shrank for a
        # reason the payload never states. A silently smaller denominator is the same
        # dishonesty as counting a harness failure as a kill, pointed the other way; a reader
        # has to be able to reconcile the two numbers from this payload alone.
        unscored, unscored_by = merge_unscored(
            [cr.unscored_by for cr in self.per_category]
        )
        d = {
            "function_key": self.function_key,
            "categories_tested": self.categories_tested,
            "total_mutants": self.total_mutants,
            "total_killed": self.total_killed,
            "total_survived": self.total_survived,
            # KNOWABILITY §10's two equivalence classes, apart (B-classes): `total_equivalent` is
            # the PROVEN count (bytecode identity), the only one the kill rate excludes, and
            # `total_candidate_equivalent` the probe agreements, which stay in its denominator.
            "total_equivalent": self.total_equivalent,
            "total_candidate_equivalent": self.total_candidate_equivalent,
            # `universe_size` counts every mutant the AST admits; `total_mutants` counts only
            # those actually MEASURED against the suite. `unscored` is the difference this run
            # is responsible for, and names why each one was not measurable.
            "unscored": unscored,
            "unscored_by": unscored_by,
            "universe_size": self.universe_size,
            "dof_total": self.dof_total,
            "dof_covered": self.dof_covered,
            "dof_pct": rate_pct(self.dof_covered, self.dof_total),
            "dof_pinned": self.dof_pinned,
            # Specification completeness: the fraction of this function's behavioral
            # dimensions an ASSERTION kill pins. 0 dimensions is nothing measured, so the empty
            # case is the named standing `none_scored` (B-classes), never 100 and never a
            # division error.
            "spec_pct": rate_pct(self.dof_pinned, self.dof_total),
            "survival_rate": round(self.survival_rate, 3),
            # Kills of any kind over the scored mutants less the PROVEN equivalents, by the one
            # derivation the rollup and the merge also call (`rates.kill_rate`).
            "effective_kill_pct": kill_rate(
                self.total_killed, self.total_mutants, self.total_equivalent
            ),
            # W#25 presentation: the count of ACTUALLY-DISTINCT obligations (redundant killed mutants
            # collapsed, each survivor its own). A reporting view over the SAME full universe —
            # `total_mutants`/`universe_size`/`COMPLETE` are unchanged; this never shrinks them.
            "distinct_obligations": self.distinct_obligations,
            # Statically subsumed mutants (Task W), carried whole so a merge and Detective read one set.
            "static_subsumed": dict(self.static_subsumed),
            "coverage_depth": self.coverage_depth,
            "execution_mode": self.execution_mode,
            "fast_mode": self.fast_mode,
            "shape_hazards": list(self.shape_hazards),
            "memory_standing": self.memory_standing,
            "determinism": self.determinism,
            "execution_standing": self.execution_standing,
            "is_gateable": self.is_gateable,
            "budget_exhausted": self.budget_exhausted,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "per_category": [
                {
                    "category": cr.category.value,
                    "total": cr.total,
                    "killed": cr.killed,
                    "survived": cr.survived,
                    "equivalent": cr.equivalent,
                    "candidate_equivalent": cr.candidate_equivalent,
                    "unscored": cr.unscored,
                    "killed_by_assertion": cr.killed_by_assertion,
                    "killed_by_crash": cr.killed_by_crash,
                    "survival_rate": round(cr.survival_rate, 3),
                }
                for cr in self.per_category
            ],
        }
        if self.kill_matrix:
            d["kill_matrix"] = self.kill_matrix
        if self.kill_relation_standing != "not_requested":
            d["kill_relation"] = self.kill_relation
            d["kill_relation_standing"] = self.kill_relation_standing
        # W#25: killed mutants this suite cannot tell apart, grouped for the reader — presentation
        # only, emitted when non-empty like the other record views, and never shrinking the universe.
        if self.empirical_redundancy_groups:
            d["empirical_redundancy_groups"] = self.empirical_redundancy_groups
        # The candidate-operator policy census (#22): enum keys -> category names for JSON, emitted
        # whenever present so a reader can audit what the policy did to every category on this target.
        if self.operator_census:
            d["operator_census"] = {
                cat.value: row for cat, row in self.operator_census.items()
            }
        if self.survivor_records:
            d["survivor_records"] = self.survivor_records
        # The value-unspecified set: true survivors PLUS crash kills. This is what a
        # SPECIFICATION consumer wants — `spec_pct` counts assertion kills alone, so a report
        # that listed only `survivor_records` would claim a gap and then name none of it, and
        # the SARIF/annotations built from it would show a clean diff under a red badge.
        # `survivor_records` stays exactly as it was: Detective reads that name.
        if self.value_survivor_records:
            d["value_survivor_records"] = self.value_survivor_records
        if self.killed_records:
            d["killed_records"] = self.killed_records
        # Which mutants `unscored_by` counts, and why each (#28): emitted when non-empty, like the
        # other record views, so a reader can act on a named mutant rather than a tally.
        if self.unscored_records:
            d["unscored_records"] = self.unscored_records
        # WHY each installed mutant was never entered, counted per named cause (#18) — the view a
        # renderer needs to say the right repair instead of one sentence for every cause.
        if self.not_entered_causes:
            d["not_entered_causes"] = self.not_entered_causes
        if self.shared_arguments:
            d["shared_arguments"] = self.shared_arguments
        if self.line_coverage:
            d["line_coverage"] = self.line_coverage
        # The proof view alongside the observed one (#17), never instead of it. A consumer
        # deciding COMPLETENESS reads this; one deciding what to RUN reads `line_coverage`.
        # Emitted only when non-empty, matching the surrounding convention — and note the
        # converged entry point emits no line data at all, so neither key appears there.
        if self.admissible_line_coverage:
            d["admissible_line_coverage"] = self.admissible_line_coverage
        # The typed per-TestId ledger the two views derive from (#17), so a certificate consumer can
        # name the exact admissible owner of each obligation instead of unioning. Serialized as
        # dicts; omitted when empty (the converged path carries none).
        if self.trace_evidence:
            d["trace_evidence"] = [
                {
                    "test_id": ev.test_id,
                    "lines": list(ev.lines),
                    "baseline_passed": ev.baseline_passed,
                    "baseline_outcome": ev.baseline_outcome,
                    "truncated": ev.truncated,
                    "contained": ev.contained,
                    "reach": ev.reach,
                    "admissible": ev.admissible,
                    "reason": ev.reason,
                    "provenance": ev.provenance,
                    **({"arcs": [list(a) for a in ev.arcs]} if ev.arcs else {}),
                }
                for ev in self.trace_evidence
            ]
        if self.executable_lines:
            d["executable_lines"] = self.executable_lines
        if self.failing_tests:
            d["failing_tests"] = self.failing_tests
        if self.containment_lost:
            d["containment_lost"] = [dict(e) for e in self.containment_lost]
        if self.test_routing:
            d["test_routing"] = dict(self.test_routing)
        return d


def _containment_lost(
    baseline: set[str], results: list[MutantResult]
) -> tuple[dict, ...]:
    """What could not be stopped during one profile, named: each baseline test whose traced run
    outlived `abandon`, then each mutant whose timed-out test did.

    `all_contained` reduces both to one bool. That is enough to refuse a gate and not enough to say
    what to do: the remedy (bound that test's blocking call, or run it in a killable process) needs
    the test, and the mutant it was running. Both profiling paths build their record here, so they
    cannot name the same loss differently. A baseline name may be a marker rather than a test,
    ``session_baseline`` or ``baseline_sizing``, when no single test is known.
    """
    lost: list[dict] = []
    for name in sorted(baseline):
        entry = {"phase": "baseline", "test": name}
        # Where the worker is parked (W#29), when the join that gave up on it recorded it: a test
        # name says whose it is, the site says what it is blocked on, and that is the remedy.
        if where := abandoned_site(name):
            entry["where"] = where
        lost.append(entry)
    for r in results:
        if r.contained:
            continue
        entry = {
            "phase": "mutation",
            "test": r.uncontained_test or "",
            "mutant_id": r.mutant.mutant_id,
            "mutant": r.mutant.description,
            "mutated_line": r.mutant.mutated_line,
        }
        if where := abandoned_site(r.uncontained_test or ""):
            entry["where"] = where
        lost.append(entry)
    return tuple(lost)


def _unscored_record(result: MutantResult, disposition: str) -> dict:
    """One mutant kept out of the denominator, named (#28): its identity, the disposition that
    kept it out, and — where one is known — the test to act on.

    Both profiling paths build the record here, for the reason `_containment_lost` gives: two
    builders of one record are two answers to one question. `test` is present only for a refused
    nested measurement, the case whose remedy is a specific test (measure it in a killable worker,
    `--isolated`, where its nested engine re-enters the lock on its own thread instead), and for a
    write the authority prevented (Detective #105), where `blocked_writes` also names the paths.
    """
    mutant = result.mutant
    record: dict[str, Any] = {
        "mutant_id": mutant.mutant_id,
        "mutant": mutant.description,
        "category": mutant.category.value,
        "mutated_line": mutant.mutated_line,
        "dimension": mutant.dimension,
        "change": _mutant_change(mutant),
        "disposition": disposition,
        "killed_by": result.killed_by,
        "contained": result.contained,
        "diff_summary": _mutant_diff(mutant),
    }
    if result.test_name:
        record["test"] = result.test_name
    if result.uncontained_test:
        record["uncontained_test"] = result.uncontained_test
    if result.refused_test:
        record["test"] = result.refused_test
    if result.blocked_writes:
        record["blocked_writes"] = list(result.blocked_writes)
    return record


def _not_entered_detail(
    result: MutantResult,
    scoped: list[Callable[..., None]],
    line_coverage: dict[str, list[int]],
    truncated: set[str],
    holders: list[dict[str, str]],
    holder_scan: str,
) -> dict[str, Any]:
    """The cause of one `not_entered` mutant, and the facts it was decided from (#18).

    ``scoped`` is the list the mutant was evaluated against; the tests that RAN are its first
    `tests_run` (the whole list when that was not recorded — an over-approximation that can only
    turn ``unreached`` into ``reached``/``unknown``, never invent ``not_reached``). ``holders`` and
    ``holder_scan`` are the function's `_original_holders` scan, computed once per profile by the
    caller; the scan's status travels with the cause, so a ``holder_not_found`` over a scan the
    budget cut reads as what it is.

    ``ended_by`` is added when the scan of tests ended on a kill — a ``timeout`` there means the
    allowance ran out before a test that reaches the function got its turn, which a reader would
    otherwise have to infer from the cause alone.
    """
    from Wesker.ci import callable_test_id

    ran = scoped if result.tests_run < 0 else scoped[: result.tests_run]
    reach = baseline_reach(
        [callable_test_id(t) for t in ran], line_coverage, sorted(truncated)
    )
    detail: dict[str, Any] = {
        "cause": not_entered_cause(reach, [h["kind"] for h in holders]),
        "reach": reach,
        "holders": [dict(h) for h in holders],
        "holder_scan": holder_scan,
    }
    if result.killed_by:
        detail["ended_by"] = result.killed_by
    return detail


def _named_unscored_record(
    result: MutantResult,
    disposition: str,
    scoped: list[Callable[..., None]],
    line_coverage: dict[str, list[int]],
    truncated: set[str],
    held: tuple[list[dict[str, str]], str] | None,
    scan_holders: Callable[[], tuple[list[dict[str, str]], str]],
) -> tuple[dict, tuple[list[dict[str, str]], str] | None]:
    """The unscored record of one mutant, with its not-entered cause where it has one (#18).

    ONE builder for every site that records an unscored mutant, because the widen re-recorded a mutant
    through the bare `_unscored_record` and dropped the cause the first pass had named: a
    decorator-captured target read "cause unclassified" on the page and routed to nothing. Returns the
    record and the holder scan (``held``, or the scan this call ran — it is computed once per profile and
    only when some mutant was not entered).
    """
    record = _unscored_record(result, disposition)
    if disposition == "not_entered":
        if held is None:
            held = scan_holders()
        record.update(
            _not_entered_detail(result, scoped, line_coverage, truncated, *held)
        )
    return record, held


# ── §6.4 Dispatch Table: Category → AST Transform ────────────────


class _BaseMutator(ast.NodeTransformer):
    """Base class for all category mutators — tracks ``applied`` state.

    Doubles as a *dimension recorder*. When ``keys`` is a list (record mode,
    entered by constructing with ``target_index=-1``), each mutator calls
    ``_note(dim_key)`` exactly once per candidate site — at the same point it
    increments ``self.current`` — so ``keys[i]`` is the behavioral dimension of
    target index ``i`` in the *identical* traversal order the transformer uses
    to consume that index. Alignment is therefore by construction, not by a
    re-implementation of the walk. When ``keys`` is ``None`` (normal mutation),
    ``_note`` is a no-op.
    """

    def __init__(self, target_index: int = 0):
        self.current = 0
        self.target = target_index
        self.applied = False
        self.keys: list[str] | None = None
        # The absolute source line the mutation changed — the exact line a test
        # must EXECUTE to observe this mutant. Captured at the fire site so
        # test-impact scoping can run only the covering tests (verdict-preserving:
        # a test that never runs the mutated line cannot kill the mutant).
        self.mutated_lineno: int | None = None

    def _mark_applied(self, node: ast.AST) -> None:
        """Record that the mutation fired at ``node`` — sets the applied flag and
        the source line changed. Mutators call this in place of a bare applied-flag
        set so every category reports WHERE it mutated with no per-category drift."""
        self.applied, self.mutated_lineno = True, getattr(node, "lineno", None)

    def _note(self, dim_key: str) -> None:
        """Record the behavioral dimension of the current candidate site."""
        if self.keys is not None:
            self.keys.append(dim_key)

    # ── Option A (Wesker#30): Exclude annotation subtrees ─────────────
    # Annotations are inert under PEP 563 / PEP 649 absent explicit
    # introspection. To keep the operator universe sound and aligned across
    # counting, recording, and transformation, mutators skip annotation subtrees
    # while preserving behavioral elements (default expressions, decorators, body).

    def visit_arg(self, node: ast.arg) -> ast.arg:
        # Parameter annotations are skipped; defaults live on ast.arguments.
        return node

    def _visit_node_list(self, nodes: list[Any]) -> list[Any]:
        new_nodes: list[Any] = []
        for item in nodes:
            if isinstance(item, ast.AST):
                res = self.visit(item)
                if res is None:
                    continue
                if isinstance(res, list):
                    new_nodes.extend(res)
                else:
                    new_nodes.append(res)
            else:
                new_nodes.append(item)
        return new_nodes

    def _visit_func_def(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        # Decorators, parameter defaults, and body are behavioral;
        # return annotations and type_params are inert.
        node.decorator_list = self._visit_node_list(node.decorator_list)
        node.args = self.visit(node.args)
        node.body = self._visit_node_list(node.body)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        return self._visit_func_def(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self._visit_func_def(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        node.decorator_list = self._visit_node_list(node.decorator_list)
        node.bases = self._visit_node_list(node.bases)
        node.keywords = self._visit_node_list(node.keywords)
        node.body = self._visit_node_list(node.body)
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        # Mutate target and value, omit annotation.
        node.target = self.visit(node.target)
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_TypeAlias(self, node: ast.AST) -> ast.AST:
        return node


class _ValueMutator(_BaseMutator):
    """Replace constants with boundary values.

    Ints carry TWO dimensions: the 0/1 COLLAPSE (is the constant read at all?)
    and an OFF-BY-ONE (is its exact value pinned?). The collapse alone lets a
    near-miss hide: ``round(cost, 2) -> round(cost, 0)`` is killed by any
    1-decimal golden value, while ``2 -> 3`` changes nothing a coarse input can
    see — only the off-by-one forces the witness that pins the exact value.
    Ints only: a float/str collapse already forces an exact-value assertion
    wherever a value test exists, and a threshold used in a comparison is
    BOUNDARY's job (its endpoint shift generates the same witness ±1 would).
    """

    # Types we can actually mutate — others (None, bytes, complex, Ellipsis)
    # are left unchanged by _mutate_constant, so we must not count them as
    # targets or mark ``applied`` when we encounter them.
    _MUTABLE_TYPES = (bool, int, float, str)

    def __init__(
        self,
        target_index: int = 0,
        docstring_positions: set[tuple[int, int]] | None = None,
    ):
        super().__init__(target_index)
        self._ds_pos = docstring_positions or set()

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if self.applied:
            return node
        if not isinstance(node.value, self._MUTABLE_TYPES):
            return node
        # Skip docstring constants — they produce equivalent mutants.
        if (
            self._ds_pos
            and isinstance(node.value, str)
            and (node.lineno, node.col_offset) in self._ds_pos
        ):
            return node
        # One dimension per alternative (mirrors _BoundaryMutator): the counter
        # derives from _alternatives, so count and visit order cannot drift.
        for repl, label in self._alternatives(node.value):
            selected = not self.applied and self.current == self.target
            self._note(label)
            self.current += 1
            if not selected:
                continue
            self._mark_applied(node)
            return ast.Constant(value=repl)
        return node

    @staticmethod
    def _alternatives(v: Any) -> list[tuple[Any, str]]:
        """Ordered (replacement value, dimension label) for one constant.

        Single source of truth: the mutator and ``_count_value_target`` both
        read it. bool is checked before int — it IS an int, and ``True + 1``
        is not a boolean dimension.
        """
        if isinstance(v, bool):
            return [(not v, "VALUE:bool")]
        if isinstance(v, int):
            collapse = 0 if v != 0 else 1
            # ±1 dodges the collapse value so the two dimensions never share a
            # mutant (v=0: collapse 1, off-by-one -1; v=-1: collapse 0, off-by-one -2).
            off1 = v + 1 if v + 1 != collapse else v - 1
            return [(collapse, "VALUE:int"), (off1, "VALUE:int~off1")]
        if isinstance(v, float):
            collapse = 0.0 if v else 1.0
            alts: list[tuple[Any, str]] = [(collapse, "VALUE:float")]
            # Hail-mary perturbations (±1.0, ±0.1), BOTH directions per delta. A float
            # literal has no canonical unit — no perturbation family can be COMPLETE
            # the way int ±1 is — so these four catch the common magnitudes cheaply
            # and no more. On a value (a rate, a multiplier) any golden capture kills
            # them; on a comparison threshold each direction shifts the edge across a
            # different interval, and only an input INSIDE that interval kills — the
            # up-mutant pins the upper side, the down-mutant the lower, so one
            # direction alone leaves half the shift class invisible (measured: a
            # 150.0 -> 149.0 hand-bug survives a suite that kills only up-perts).
            # What survives is the ask it is: the human holds the domain knowledge,
            # and `flag` is how they spend it. NaN never perturbs (x+d is NaN,
            # ==-invisible); a delta lost to float magnitude (1e20+0.1 == 1e20) or
            # landing on the collapse drops out rather than duplicating a mutant.
            if not math.isnan(v):
                for delta, label in (
                    (1.0, "VALUE:float~pert+1"),
                    (-1.0, "VALUE:float~pert-1"),
                    (0.1, "VALUE:float~pert+01"),
                    (-0.1, "VALUE:float~pert-01"),
                ):
                    cand = v + delta
                    if cand != v and cand != collapse:
                        alts.append((cand, label))
            return alts
        if isinstance(v, str):
            return [("" if v else "mutated", "VALUE:str")]
        return []


class _BoundaryMutator(_BaseMutator):
    """Relational-operator mutation (ROR), complete for a comparison.

    Four independent questions per operator, each its own behavioral dimension:

      * BOUNDARY shift (``<`` -> ``<=``) — is the endpoint pinned?
      * DIRECTION reversal (``<`` -> ``>``) — is the ordering pinned?
      * EQUALITY collapse (``<`` -> ``==``) — is the RANGE pinned, or only the point?
        A suite testing one value either side of a threshold kills the shift and the
        reversal while never distinguishing "less than" from "exactly equal".
      * PREDICATE constant (``x < y`` -> ``True`` / ``False``) — does the branch matter
        at all? This is the classic ROR pair, and it is the one that catches a condition
        no test ever drives both ways: dead branches, defensive guards nothing exercises.

    Identity/membership operators (``is``, ``in``) take the flip only — there is no
    ordering to reverse and no meaningful equality collapse.

    ``_alternatives`` is the single source of truth: the mutator and
    ``_count_boundary_target`` both read it, so the target count and the visit order
    cannot drift.
    """

    # Boundary / predicate flip — the always-present alternative for every
    # comparison operator.
    _SWAP: ClassVar[dict[type, type]] = {
        ast.Lt: ast.LtE,
        ast.LtE: ast.Lt,
        ast.Gt: ast.GtE,
        ast.GtE: ast.Gt,
        ast.Eq: ast.NotEq,
        ast.NotEq: ast.Eq,
        # Identity / membership predicate flips — whole operator classes that
        # previously produced no mutant, leaving a real behavioral DOF unpinned.
        ast.Is: ast.IsNot,
        ast.IsNot: ast.Is,
        ast.In: ast.NotIn,
        ast.NotIn: ast.In,
    }

    # Direction reversal — a SECOND alternative on ordering comparisons only.
    # Distinct behavioral DOF from the boundary shift (`<` vs `>` vs `<=`).
    _DIRECTION: ClassVar[dict[type, type]] = {
        ast.Lt: ast.Gt,
        ast.Gt: ast.Lt,
        ast.LtE: ast.GtE,
        ast.GtE: ast.LtE,
    }

    # Equality collapse — a THIRD alternative on orderings: does the suite pin a RANGE,
    # or merely a point? Absent, an ordering whose tests only probe equality looks pinned.
    _EQUALITY: ClassVar[dict[type, type]] = {
        ast.Lt: ast.Eq,
        ast.Gt: ast.Eq,
        ast.LtE: ast.Eq,
        ast.GtE: ast.Eq,
    }

    @staticmethod
    def _alternatives(op: ast.cmpop) -> list[tuple[Any, str]]:
        """Ordered (replacement, dimension label) for one comparison operator.

        A replacement is either a ``cmpop`` CLASS (swap the operator) or a ``bool``
        (replace the whole comparison with that constant). Single source of truth for
        the mutation dimensions, so the mutator and ``_count_boundary_target`` cannot
        drift.
        """
        alts: list[tuple[Any, str]] = []
        name = type(op).__name__
        boundary = _BoundaryMutator._SWAP.get(type(op))
        if boundary is not None:
            alts.append((boundary, f"BOUNDARY:{name}"))
        direction = _BoundaryMutator._DIRECTION.get(type(op))
        if direction is not None:
            alts.append((direction, f"BOUNDARY:{name}~dir"))
        equality = _BoundaryMutator._EQUALITY.get(type(op))
        if equality is not None:
            alts.append((equality, f"BOUNDARY:{name}~eq"))
        if boundary is not None:
            # Predicate constants — only where an operator is recognised at all, so an
            # exotic comparison stays a single dead dimension rather than sprouting two.
            alts.append((True, f"BOUNDARY:{name}~true"))
            alts.append((False, f"BOUNDARY:{name}~false"))
        return alts

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        new_ops = list(node.ops)
        for pos, op in enumerate(node.ops):
            alts = self._alternatives(op)
            if not alts:
                # No swap for this op → dead dimension (still one entry per op),
                # sinks to the end of the greedy order.
                self._note(_DEAD_DIM)
                self.current += 1
                continue
            # One dimension per alternative; apply the one the target selects.
            for repl, label in alts:
                selected = not self.applied and self.current == self.target
                self._note(label)
                self.current += 1
                if not selected:
                    continue
                if isinstance(repl, bool):
                    # Replace the ENTIRE comparison — a chained compare collapses too,
                    # which is correct: the predicate's value is what the branch reads.
                    self._mark_applied(node)
                    return ast.Constant(value=repl)
                new_ops[pos] = repl()
                self._mark_applied(node)
        node.ops = new_ops
        return self.generic_visit(node)


def _stmt_call_ids(root: ast.AST) -> set[int]:
    """ids of Call nodes in expression-STATEMENT position (``log.info(x)``,
    ``items.append(y)``). Their value is discarded, so unwrap (call -> first
    arg) is a guaranteed-equivalent no-op there — and SDL already owns the
    "does this discarded call do anything?" question by deleting the statement.
    ids are safe here: the set is built and consumed within one traversal of
    one live tree, never persisted (contrast ``_deletable_stmt_ids``)."""
    return {
        id(stmt.value)
        for stmt in ast.walk(root)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
    }


def _swap_arg_keys(node: ast.Call) -> list[str] | None:
    """Each positional argument of ``node`` as ``ast.dump`` spells it (W#53): position-free, so two
    identical expressions on different columns compare equal and their transposition is not asked.

    None below two arguments, where there is no pair to compare: `_alternatives` runs on every call
    site of every mutant's generation, and dumping arguments no pair can use was measurable there.
    """
    if len(node.args) < 2:
        return None
    return [ast.dump(arg) for arg in node.args]


class _SwapMutator(_BaseMutator):
    """Call-shape mutations: transpose adjacent arguments, or unwrap the call.

    Per call site, one dimension per alternative (mirrors _BoundaryMutator):

      * a TRANSPOSITION per adjacent argument pair — ``f(a, b, c)`` carries
        (a,b) and (b,c). The first pair keeps the bare ``SWAP:<callee>`` label
        the universe has always had; later pairs get ``~p<i>``.
      * an UNWRAP (``f(x, ...) -> x``) when the call's value is USED — the
        "does this call do anything the suite can see?" question. It forces a
        witness where the call is observable: ``round(cost, 2) -> cost``
        demands an input with 3+ decimals, which also pins the ndigits
        constant no VALUE collapse can reach. Skipped in expression-statement
        position (guaranteed-equivalent there) and for a starred first arg.

    ``_alternatives`` is the single source of truth: the mutator and
    ``_count_targets``'s SWAP case both read it, so the target count and the
    visit order cannot drift.
    """

    def __init__(self, target_index: int = 0):
        super().__init__(target_index)
        self._stmt_ids: set[int] | None = None
        self._bindings: dict[str, str] | None = None

    def visit(self, node: ast.AST) -> ast.AST:
        # The first visit sees the root: capture statement-position calls and the
        # function's bound names once, so per-Call eligibility below needs no
        # parent pointers.
        if self._stmt_ids is None:
            self._stmt_ids = _stmt_call_ids(node)
            self._bindings = _scope_bindings(node)
        return super().visit(node)

    # The curated callee-dual table (issue #5). Small and boring ON PURPOSE — every
    # entry inflates every universe that calls it (measured before adding: the whole
    # table costs +0.33% universe on Detective, +0.46% on Wesker). Symmetric pairs;
    # `sorted(reverse=)` deliberately excluded until a measured case wants it.
    _DUALS: ClassVar[dict[str, str]] = {
        "min": "max",
        "max": "min",
        "any": "all",
        "all": "any",
        "floor": "ceil",
        "ceil": "floor",
    }

    @staticmethod
    def _dual_eligible(node: ast.Call, bindings: dict[str, str]) -> bool:
        """Only a callee that RESOLVES to the curated table gets a dual dimension.

        Resolution, not spelling (issue #5, second round): an attribute callee
        qualifies only when its qualifier is PROVEN to be the stdlib ``math`` module —
        the literal unbound name ``math``, or any alias whose import provenance is
        ``math`` (``import math as m``) — so ``import numpy as math; math.floor``
        never qualifies. A bare-name callee qualifies as an unbound builtin
        (``min``/``max``/``any``/``all``) or as a name imported FROM math
        (``from math import floor``); a param/local/def shadow or a foreign import
        (``from custom import min``) is the user's object, whose dual the table never
        promised. Bare ``floor``/``ceil`` with no visible import is unresolvable and
        abstains — they are not builtins.
        """
        f = node.func
        if isinstance(f, ast.Attribute):
            if f.attr not in ("floor", "ceil") or not isinstance(f.value, ast.Name):
                return False
            provenance = bindings.get(f.value.id)
            if provenance is None:
                return (
                    f.value.id == "math"
                )  # module-level `import math` is the one sane reading
            return provenance == "import:math"
        if isinstance(f, ast.Name) and f.id in _SwapMutator._DUALS:
            provenance = bindings.get(f.id)
            if provenance is None:
                return f.id in (
                    "min",
                    "max",
                    "any",
                    "all",
                )  # builtins; bare floor/ceil abstain
            return provenance == "import:math"
        return False

    @staticmethod
    def _alternatives(
        node: ast.Call, stmt_ids: set[int], bindings: dict[str, str] | None = None
    ) -> list[tuple[Any, str]]:
        """Ordered (spec, dimension label) for one call site — a spec is the ``(i, j)`` pair of
        positional indices to transpose, ``"unwrap"``, or ``"dual"`` (swap the callee for its
        curated dual: ``min``↔``max``, ``any``↔``all``, ``math.floor``↔``math.ceil``). The dual
        expresses the wrong-fold-direction bug class no argument transposition can reach —
        ``min(a, b)`` and ``max(a, b)`` take the same arguments in every order.

        EVERY pair is a question, not just the neighbours (policy 7). Through policy 6 this asked
        only ``(i, i + 1)``, so ``g(c, b, a)`` — the first-and-third transposition — was never a
        question, and a suite that happened to repeat a value across those positions read complete
        while that rewrite passed it. :func:`swap_plan` selects which pairs are ASKED under the hard
        per-call-site budget; what it withholds is counted by the census, never dropped and never
        read as verified.

        Emission ORDER is deliberate: asked neighbours first, in policy 6's order, then ``~unwrap``
        and ``~dual``, and only then the farther pairs. Every label a call site already emitted keeps
        its position in the sequence, so per-site prefixes do not shift under the new questions.
        """
        name = _callee_name(node)
        asked, _withheld = swap_plan(
            len(node.args), SWAP_PAIR_BUDGET, _swap_arg_keys(node)
        )
        alts: list[tuple[Any, str]] = []
        for i, j in asked:
            if j == i + 1:
                alts.append(((i, j), swap_label(name, i, j)))
        if (
            node.args
            and not isinstance(node.args[0], ast.Starred)
            and id(node) not in stmt_ids
        ):
            alts.append(("unwrap", f"SWAP:{name}~unwrap"))
        if _SwapMutator._dual_eligible(node, bindings or {}):
            alts.append(("dual", f"SWAP:{name}~dual"))
        for i, j in asked:
            if j != i + 1:
                alts.append(((i, j), swap_label(name, i, j)))
        return alts

    @staticmethod
    def _withheld(node: ast.Call) -> int:
        """Argument-order questions the budget did not ask at this call site (policy 7).

        The SAME :func:`swap_plan` call that decides what ``_alternatives`` emits decides what this
        reports, so generation and the census cannot disagree about what was left unasked. Capping
        ``_alternatives`` alone would have hidden the remainder: the reader would see a smaller
        universe with nothing saying a question had been withheld, which is precisely the "absence
        of evidence read as evidence of absence" this project refuses.
        """
        return swap_plan(len(node.args), SWAP_PAIR_BUDGET, _swap_arg_keys(node))[1]

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        for spec, label in self._alternatives(
            node, self._stmt_ids or set(), self._bindings or {}
        ):
            selected = not self.applied and self.current == self.target
            self._note(label)
            self.current += 1
            if not selected:
                continue
            self._mark_applied(node)
            if spec == "unwrap":
                # Returned as-is, unvisited: applied is set, so no site after
                # this one is consumed anywhere in the tree this pass — the
                # skipped subtree costs nothing (record mode never fires this
                # branch, so key alignment is untouched).
                return node.args[0]
            if spec == "dual":
                dual = self._DUALS[_callee_name(node)]
                if isinstance(node.func, ast.Name):
                    node.func = ast.copy_location(
                        ast.Name(id=dual, ctx=ast.Load()), node.func
                    )
                elif isinstance(node.func, ast.Attribute):
                    # Swap only the attr, keep the value (math.floor -> math.ceil).
                    node.func = ast.copy_location(
                        ast.Attribute(value=node.func.value, attr=dual, ctx=ast.Load()),
                        node.func,
                    )
                # No third case TODAY: `_callee_name` reports anything that is neither a Name
                # nor an Attribute as "call", and "call" is not a dual. It was a bare `else`
                # reading `node.func.value`, so the day someone adds "call" to `_DUALS` the
                # mutator raises AttributeError on `f[i](x)` instead of declining to mutate it.
                # Naming the branch it actually handles keeps the invariant checkable.
                continue
            # The spec is the PAIR of positional indices to transpose — adjacent or not (policy 7).
            left, right = spec
            node.args = list(node.args)
            node.args[left], node.args[right] = node.args[right], node.args[left]
        return self.generic_visit(node)


def _is_none_constant(node: ast.AST) -> bool:
    """Whether an expression is the literal ``None`` — the value STATE's return_none writes."""
    return isinstance(node, ast.Constant) and node.value is None


class _StateMutator(_BaseMutator):
    """Remove self.x writes (plain, annotated, and augmented spellings — all
    three are the same behavioral question per attribute), replace return with
    return None, or swap break ↔ continue (loop_flow mode) — "leave the loop"
    and "skip this iteration" are one keyword apart and a classic transposition
    bug; no other operator can express it (SDL deletes the statement, which
    crashes nothing and reads as unreachable-code noise instead of the
    control-flow question). AnnAssign/AugAssign self-writes joined under
    policy 3 (measured cost: +28 targets / +0.31% on Wesker's own package,
    +4 / +0.03% on Detective's)."""

    def __init__(self, target_index: int = 0, mode: str = "remove_assign"):
        super().__init__(target_index)
        self.mode = mode

    def visit_Assign(self, node: ast.Assign) -> ast.AST | None:
        if self.applied or self.mode != "remove_assign":
            return node
        for target in node.targets:
            # One predicate for "is this a self.x write", shared by all three
            # write spellings (Assign / AnnAssign / AugAssign below).
            if _is_self_assign(target):
                if self.current == self.target:
                    self._mark_applied(node)
                    # Un-bind exactly THIS target. `self.a = self.b = x` asks
                    # two distinct questions (is a's write observed? is b's?),
                    # and replacing the whole statement answered both with ONE
                    # mutant — two dimensions whose mutants were byte-identical
                    # (same content id), and a kill via `a` said nothing about
                    # `b`. Per-target removal mirrors BOUNDARY's chained-
                    # compare precedent: mutate one part, keep the rest. A
                    # statement left with no targets becomes `pass`, which
                    # keeps every single-target mutant byte-identical to the
                    # policy-3 universe.
                    remaining = [t for t in node.targets if t is not target]
                    if not remaining:
                        return ast.Pass()
                    node.targets = remaining
                    return node
                self._note(f"STATE:remove_assign:{target.attr}")
                self.current += 1
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        # `self.x: T = v` writes state exactly as the unannotated spelling does
        # (the annotation on an attribute target has no runtime effect), and it
        # was invisible to this mode until the counter migration exposed the
        # gap: the old signal filter listed STATE for annotated-assign
        # __init__s while the engine had zero targets. A valueless
        # `self.x: T` declares and writes nothing — not a target. Same
        # dimension label as the plain spelling: however the write is spelled,
        # "is the write to self.x observed?" is one behavioral question.
        if self.applied or self.mode != "remove_assign":
            return node
        if node.value is not None and _is_self_assign(node.target):
            if self.current == self.target:
                self._mark_applied(node)
                return ast.Pass()
            self._note(f"STATE:remove_assign:{node.target.attr}")
            self.current += 1
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        # `self.x += v` -> pass keeps the PRIOR value — the same rationale as
        # STMT's rebinding deletion (`total = abs(total)`): in an original
        # that runs, the attribute was already readable, so dropping the
        # update cannot raise; what dies is exactly the state change a
        # refactor most plausibly loses.
        if self.applied or self.mode != "remove_assign":
            return node
        if _is_self_assign(node.target):
            if self.current == self.target:
                self._mark_applied(node)
                return ast.Pass()
            self._note(f"STATE:remove_assign:{node.target.attr}")
            self.current += 1
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        if self.applied or self.mode != "return_none":
            return node
        # `return None` is not a target: rewriting it to `return None` is the original program, a
        # survivor with an empty diff that no test can kill and no reader can act on.
        if node.value is not None and not _is_none_constant(node.value):
            if self.current == self.target:
                self._mark_applied(node)
                return ast.Return(value=ast.Constant(value=None))
            self._note("STATE:return_none")
            self.current += 1
        return node

    def visit_Break(self, node: ast.Break) -> ast.AST:
        if self.applied or self.mode != "loop_flow":
            return node
        if self.current == self.target:
            self._mark_applied(node)
            return ast.Continue()
        self._note("STATE:loop_flow:break")
        self.current += 1
        return node

    def visit_Continue(self, node: ast.Continue) -> ast.AST:
        if self.applied or self.mode != "loop_flow":
            return node
        if self.current == self.target:
            self._mark_applied(node)
            return ast.Break()
        self._note("STATE:loop_flow:continue")
        self.current += 1
        return node


class _TypeMutator(_BaseMutator):
    """Replace isinstance(x, T) with True."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id == "isinstance":
            if self.current == self.target:
                self._mark_applied(node)
                return ast.Constant(value=True)
            self._note(f"TYPE:{_isinstance_type_name(node)}")
            self.current += 1
        return self.generic_visit(node)


def _exc_type_name(node: ast.AST | None) -> str:
    """Readable name for a raised/caught exception expression."""
    if node is None:
        return "bare"
    if isinstance(node, ast.Call):
        return _exc_type_name(node.func)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Tuple):
        return ",".join(_exc_type_name(e) for e in node.elts)
    return type(node).__name__


def _swapped_exc(name: str) -> str:
    """A DIFFERENT builtin exception to raise instead of ``name``.

    A builtin, because the mutant's namespace is seeded from the source module's globals:
    a sentinel class of our own would not resolve there and the mutant would die of
    NameError — a crash kill that measures our plumbing, not the suite.
    """
    return "TypeError" if name == "ValueError" else "ValueError"


class _ExceptionMutator(_BaseMutator):
    """Exception-behavior mutation — the operator class Wesker had none of.

    Nothing else in the taxonomy touches exceptions: no operator changes a raised type,
    swallows a handler, or widens what is caught. That is the gap that bites REFACTORING
    hardest, because moving code across a ``try`` boundary changes exactly this and
    nothing in the universe pins it — the extracted block that used to raise inside the
    ``try`` now raises inside a helper called from somewhere else. A suite can be at
    100% and not notice.

    Three independent questions, each its own greedy dimension:

      * ``raise X(...)`` -> ``raise <other builtin>(...)`` — does any test pin the TYPE?
        A suite asserting ``pytest.raises(ValueError)`` kills it; one asserting
        ``pytest.raises(Exception)`` does not, and should not — it genuinely did not
        pin the type.
      * ``except X: <body>`` -> ``except X: pass`` — does any test notice the handler
        stopped doing its work? This is exception SWALLOWING, the failure mode where an
        error is silently discarded.
      * ``except X:`` -> ``except BaseException:`` — does any test notice the handler
        now catches strictly more? A refactor that widens a catch swallows errors that
        used to propagate.

    A handler whose body is already ``pass`` is skipped for the swallow mode: replacing
    ``pass`` with ``pass`` is an equivalent mutant by construction, and generating it
    would inflate the universe with a guaranteed survivor.
    """

    def __init__(self, target: int, mode: str = "raise_type", *a, **k) -> None:  # type: ignore[no-untyped-def]
        super().__init__(target, *a, **k)
        self.mode = mode

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if self.mode != "raise_type" or self.applied or node.exc is None:
            return self.generic_visit(node)
        name = _exc_type_name(node.exc)
        if self.current == self.target:
            repl = ast.Name(id=_swapped_exc(name), ctx=ast.Load())
            if isinstance(node.exc, ast.Call):
                node.exc = ast.Call(
                    func=repl, args=node.exc.args, keywords=node.exc.keywords
                )
            else:
                node.exc = ast.Call(func=repl, args=[], keywords=[])
            self._mark_applied(node)
            return node
        self._note(f"EXCEPTION:raise:{name}")
        self.current += 1
        return self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        name = _exc_type_name(node.type)
        if self.mode == "handler_swallow":
            if not _handler_is_noop(node):
                if self.current == self.target:
                    node.body = [ast.Pass()]
                    self._mark_applied(node)
                    return node
                self._note(f"EXCEPTION:swallow:{name}")
                self.current += 1
        elif self.mode == "handler_broaden" and node.type is not None:
            if self.current == self.target:
                node.type = ast.Name(id="BaseException", ctx=ast.Load())
                self._mark_applied(node)
                return node
            self._note(f"EXCEPTION:broaden:{name}")
            self.current += 1
        return self.generic_visit(node)


# μ⁻ Fork 2 rewrites built from expression templates (Def. 11.8 (i)–(v), (vii)). ``__mu_value__``
# marks the ONE place the original return value goes, and every template evaluates it exactly once:
# a perturbation is p ∘ f (the operator post-composed on the output), so the return expression's own
# side effects must happen once, as they do in f. A template that needs the value more than once, or
# not at all (a constant), binds it through a lambda parameter (``__mu_v``); evaluating it twice, or
# skipping it, would perturb more than the output. (return_none/return_const/return_nan above predate
# this and drop the expression; they keep that shape because their ids and diffs are flag identity.)
# Builtins and stdlib modules are reached through ``__import__``, so a parameter, local or global
# named ``type``, ``round`` or ``min`` cannot turn the perturbation into a different function. Each
# template is TOTAL on every type its mode is applicable to (Prop. 11.11: it never raises there) and
# deterministic: a set element is chosen by the least ``repr``, never by iteration order, which
# PYTHONHASHSEED moves between processes. A dispatching template falls through to the value
# unchanged only for a type outside its mode's applicable set, which Fork 2 never emits it for.
_MU_VALUE = "__mu_value__"
_OUTPUT_TEMPLATES: dict[str, str] = {
    # (i) universal: the type's canonical zero, and the same value as a different type
    "return_zero_of": '__import__("builtins").type(__mu_value__)()',
    "return_type": (
        '(lambda __mu_v, __mu_b=__import__("builtins"): '
        '__mu_v.encode("utf-8", "surrogatepass") if __mu_b.type(__mu_v) is __mu_b.str '
        'else __mu_v.decode("latin-1") if __mu_b.type(__mu_v) is __mu_b.bytes '
        "else __mu_b.int(__mu_v) if __mu_b.type(__mu_v) is __mu_b.bool "
        'else __import__("decimal").Decimal(__mu_v) '
        "if __mu_b.type(__mu_v) in (__mu_b.int, __mu_b.float) "
        "else __mu_v)(__mu_value__)"
    ),
    # (ii) boolean
    "return_not": "not __mu_value__",
    "return_true": "(lambda __mu_v: True)(__mu_value__)",
    "return_false": "(lambda __mu_v: False)(__mu_value__)",
    # (iii) numeric
    "return_plus_one": "__mu_value__ + 1",
    "return_minus_one": "__mu_value__ - 1",
    "return_next_up": '__import__("math").nextafter(__mu_value__, __import__("math").inf)',
    "return_next_down": '__import__("math").nextafter(__mu_value__, -__import__("math").inf)',
    "return_scale": "__mu_value__ * 2",
    "return_round": '__import__("builtins").round(__mu_value__, 0)',
    "return_inf": '(lambda __mu_v: __import__("math").inf)(__mu_value__)',
    # (iv) string
    "return_truncate": "__mu_value__[:-1]",
    "return_swapcase": "__mu_value__.swapcase()",
    "return_pad": '__mu_value__ + " "',
    "return_reverse": "__mu_value__[::-1]",
    # (v) container. A dict's drop is its drop-field; its default-field is return_field_default.
    "return_drop": (
        '(lambda __mu_v, __mu_b=__import__("builtins"): '
        "__mu_v[:-1] if __mu_b.type(__mu_v) in (__mu_b.list, __mu_b.tuple) "
        "else __mu_b.dict(__mu_b.list(__mu_v.items())[:-1]) "
        "if __mu_b.type(__mu_v) is __mu_b.dict "
        "else __mu_v - {__mu_b.min(__mu_v, key=__mu_b.repr)} "
        "if __mu_v and __mu_b.type(__mu_v) in (__mu_b.set, __mu_b.frozenset) "
        "else __mu_v)(__mu_value__)"
    ),
    "return_duplicate": "(lambda __mu_v: __mu_v + __mu_v[-1:])(__mu_value__)",
    "return_singleton": (
        '(lambda __mu_v, __mu_b=__import__("builtins"): '
        "__mu_v[:1] if __mu_b.type(__mu_v) in (__mu_b.list, __mu_b.tuple) "
        "else __mu_v & {__mu_b.min(__mu_v, key=__mu_b.repr)} "
        "if __mu_v and __mu_b.type(__mu_v) in (__mu_b.set, __mu_b.frozenset) "
        "else __mu_v)(__mu_value__)"
    ),
    "return_ctype": (
        '(lambda __mu_v, __mu_b=__import__("builtins"): '
        "__mu_b.tuple(__mu_v) if __mu_b.type(__mu_v) is __mu_b.list "
        "else __mu_b.list(__mu_v) if __mu_b.type(__mu_v) is __mu_b.tuple "
        "else __mu_b.frozenset(__mu_v) if __mu_b.type(__mu_v) is __mu_b.set "
        "else __mu_b.set(__mu_v) if __mu_b.type(__mu_v) is __mu_b.frozenset "
        "else __mu_v)(__mu_value__)"
    ),
    "return_field_default": (
        '(lambda __mu_v, __mu_b=__import__("builtins"): '
        "{**__mu_v, __mu_b.list(__mu_v)[-1]: None} if __mu_v else __mu_v)(__mu_value__)"
    ),
    # (vii) ordered: a local transposition, and the adjacent date, datetime or timedelta
    "return_sortbreak": "(lambda __mu_v: __mu_v[1:2] + __mu_v[:1] + __mu_v[2:])(__mu_value__)",
    "return_adjacent": (
        '(lambda __mu_v, __mu_b=__import__("builtins"), __mu_d=__import__("datetime"): '
        "(__mu_v + __mu_d.timedelta(microseconds=1) "
        "if __mu_v.replace(tzinfo=None) < __mu_d.datetime.max "
        "else __mu_v - __mu_d.timedelta(microseconds=1)) "
        "if __mu_b.type(__mu_v) is __mu_d.datetime "
        "else (__mu_v + __mu_d.timedelta(days=1) if __mu_v < __mu_d.date.max "
        "else __mu_v - __mu_d.timedelta(days=1)) "
        "if __mu_b.type(__mu_v) is __mu_d.date "
        "else (__mu_v + __mu_d.timedelta(microseconds=1) if __mu_v < __mu_d.timedelta.max "
        "else __mu_v - __mu_d.timedelta(microseconds=1)) "
        "if __mu_b.type(__mu_v) is __mu_d.timedelta "
        "else __mu_v)(__mu_value__)"
    ),
}

# A template whose result is a constant still evaluates the return, so the syntactic no-op check in
# `_OutputMutator._perturbed` cannot see that `return True` under →True is the original program. Its
# constant is named here so that case is skipped as the guaranteed-equivalent it is.
_OUTPUT_TEMPLATE_CONSTANT: dict[str, bool] = {
    "return_true": True,
    "return_false": False,
}


@functools.cache
def _output_template(src: str) -> ast.expr:
    """The parsed template expression (cached; callers deep-copy before use)."""
    return ast.parse(src, mode="eval").body


def _instantiate_output_template(src: str, value: ast.expr) -> ast.expr:
    """The template with its ``__mu_value__`` load replaced by a copy of the return value.

    Every template node takes the return value's source position, as a hand-built rewrite takes
    the return's from ``fix_missing_locations``; the parse alone would leave them all at line 1."""
    tree = copy.deepcopy(_output_template(src))
    for node in ast.walk(tree):
        if "lineno" in node._attributes:
            ast.copy_location(node, value)

    class _Place(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.AST:
            return copy.deepcopy(value) if node.id == _MU_VALUE else node

    return _Place().visit(tree)


def _templated_return(mode: str, value: ast.expr) -> ast.expr | None:
    """One of Def. 11.8's Form A templates instantiated over the return value (#44), or None when
    the return already IS that template's constant: a no-op, never a target."""
    if (
        mode in _OUTPUT_TEMPLATE_CONSTANT
        and isinstance(value, ast.Constant)
        and value.value is _OUTPUT_TEMPLATE_CONSTANT[mode]
    ):
        return None
    return _instantiate_output_template(_OUTPUT_TEMPLATES[mode], value)


class _OutputMutator(_BaseMutator):
    """Output-space (codomain) perturbation — μ⁻ Form A (return-site rewrite).

    Rewrites ``return <expr>`` to ``return <perturbation>`` for one of three
    ALWAYS-APPLICABLE sub-modes, so each perturbation is an ordinary AST mutant that rides
    ``evaluate_mutant`` / ``check_equivalent`` / the greedy cover with no new machinery.
    All-green covering tests under the perturbation means that output dimension is UNPINNED
    — the negative-DOF polarity (a surviving mutant): ``unpinned(p) ⇔ ∀t: t(f ⊕ p) passes``.

    The three sub-modes are the independence pair plus existence — the value-space analogues
    of the MC/DC independence conditions, caught by no positive operator:

      * ``return_none``     — ``return None``: does any test pin that the output EXISTS?
      * ``return_const``    — ``return 0`` (a fixed, input-independent value): does the output
        DEPEND ON THE INPUT, or would a constant pass every covering test?
      * ``return_identity`` — ``return <first param>``: is the output a NON-TRIVIAL TRANSFORM
        of its input, or would returning an argument unchanged pass?

    All three are total on any value — they never raise on application — so no perturbation
    here can be mis-typed to the codomain. The type-conditional family (→negate/→empty/→NaN/…)
    and the UNDEFINED disposition it needs are Fork 2 / Form B, not this skeleton. A
    perturbation syntactically identical to the original return value is a guaranteed-equivalent
    and is NOT a target (mirrors _ExceptionMutator's no-op skip), so the universe carries no
    built-in survivor. Only the TARGET function's own returns are its codomain: a return inside
    a nested def is that helper's codomain and is skipped.
    """

    def __init__(self, target: int, mode: str = "return_none", *a, **k) -> None:  # type: ignore[no-untyped-def]
        super().__init__(target, *a, **k)
        self.mode = mode
        self._entered = False
        self._params: list[str] = []

    def visit_FunctionDef(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.AST:
        if self._entered:
            # A nested function: its returns are its own codomain, not the target's.
            return node
        self._entered = True
        self._params = [
            a.arg
            for a in (node.args.posonlyargs + node.args.args)
            if a.arg not in ("self", "cls")
        ]
        return self._visit_func_def(node)

    # One body for both: it reads only `args`, which sync and async defs share.
    visit_AsyncFunctionDef = visit_FunctionDef

    def _perturbed(self, value: ast.expr) -> ast.expr | None:
        """The replacement return-value node for this sub-mode, or None when the
        perturbation is a no-op on this value (a guaranteed-equivalent, not a target).

        The always-applicable sub-modes (return_none/const/identity, Fork 1) are total on any
        value. The type-conditional sub-modes (Fork 2) are emitted only for an OBSERVED codomain
        type (:func:`_output_sub_modes`), so each is applied only where it cannot raise:
        ``-(x)``/``abs(x)`` on a numeric return, ``type(x)()`` on a sized return (its empty),
        ``x[::-1]`` on a sequence, ``float('nan')`` on a float, and the rest of Def. 11.8's Form A
        operators instantiated from :data:`_OUTPUT_TEMPLATES`."""
        repl: ast.expr | None
        if self.mode == "return_none":
            repl = ast.Constant(value=None)
        elif self.mode == "return_const":
            repl = ast.Constant(value=0)
        elif self.mode == "return_identity":
            if not self._params:
                return None
            repl = ast.Name(id=self._params[0], ctx=ast.Load())
        elif self.mode == "return_negate":
            repl = ast.UnaryOp(op=ast.USub(), operand=value)
        elif self.mode == "return_abs":
            repl = ast.Call(
                func=ast.Name(id="abs", ctx=ast.Load()), args=[value], keywords=[]
            )
        elif self.mode == "return_nan":
            repl = ast.Call(
                func=ast.Name(id="float", ctx=ast.Load()),
                args=[ast.Constant(value="nan")],
                keywords=[],
            )
        elif self.mode == "return_empty":
            # type(x)() — the observed type's empty inhabitant; safe because the sub-mode is
            # emitted only for an observed sized type (str/bytes/list/tuple/dict/set).
            repl = ast.Call(
                func=ast.Call(
                    func=ast.Name(id="type", ctx=ast.Load()), args=[value], keywords=[]
                ),
                args=[],
                keywords=[],
            )
        elif self.mode == "return_reorder":
            # x[::-1] — reversal; emitted only for an observed sequence (list/tuple).
            repl = ast.Subscript(
                value=value,
                slice=ast.Slice(
                    lower=None,
                    upper=None,
                    step=ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=1)),
                ),
                ctx=ast.Load(),
            )
        elif self.mode in _OUTPUT_TEMPLATES:
            repl = _templated_return(self.mode, value)
        else:
            return None
        if repl is None or ast.dump(repl) == ast.dump(value):
            return None  # no-op: the return already IS this value (or this template's constant)
        return repl

    def visit_Return(self, node: ast.Return) -> ast.AST:
        if self.applied or node.value is None:
            return self.generic_visit(node)
        repl = self._perturbed(node.value)
        if repl is None:
            return self.generic_visit(node)  # not an eligible target for this sub-mode
        if self.current == self.target:
            node.value = repl
            self._mark_applied(node)
            return node
        self._note(f"OUTPUT:{self.mode}:{node.lineno}")
        self.current += 1
        return self.generic_visit(node)


def _handler_is_noop(node: ast.ExceptHandler) -> bool:
    """True when a handler's body is already a no-op, so swallowing it changes nothing."""
    return len(node.body) == 1 and isinstance(node.body[0], ast.Pass)


# str methods that return str when the receiver is str. Small and boring on
# purpose (the _DUALS discipline): every entry widens what `_statically_str`
# can prove, and a wrong entry would delete a live dimension — the one error
# the completeness claim cannot survive.
_STR_RETURNING_METHODS = frozenset(
    {
        "join",
        "format",
        "replace",
        "strip",
        "lstrip",
        "rstrip",
        "upper",
        "lower",
        "casefold",
        "title",
        "capitalize",
    }
)


def _statically_str(node: ast.AST) -> bool:
    """True only when ``node`` PROVABLY evaluates to str in an original that
    runs: a str literal, an f-string, a str-returning method on a provably-str
    receiver, or an Add of two provably-str operands. Deliberately excludes
    annotations (they can lie) and one-sided Adds (``'a' + x`` can meet a
    custom ``__radd__`` returning anything). Issue #12."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _STR_RETURNING_METHODS
    ):
        return _statically_str(node.func.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _statically_str(node.left) and _statically_str(node.right)
    return False


def _type_impossible_swap(node: ast.BinOp) -> bool:
    """True when every swap of this operator is crash-only BY TYPE, so the
    mutant would measure reachability, not specification (issue #12 — the
    same principle that keeps first-binding deletions and non-mutable
    constants out of the universe).

    Provable cases only:
      * ``str + str`` — ``str - str`` fails both dunder lookups on every input;
      * ``str * int-literal`` (either order) — ``str / int`` likewise.
    A one-sided ``'a' + x`` stays IN the universe: ``x`` may carry an
    ``__radd__``/``__rsub__`` that makes the swap behavioral.
    """
    if isinstance(node.op, ast.Add):
        return _statically_str(node.left) and _statically_str(node.right)
    if isinstance(node.op, ast.Mult):

        def int_literal(n: ast.AST) -> bool:
            # bool is an int; a bool literal stays in the universe.
            return isinstance(n, ast.Constant) and type(n.value) is int

        return (_statically_str(node.left) and int_literal(node.right)) or (
            int_literal(node.left) and _statically_str(node.right)
        )
    return False


class _ArithmeticMutator(_BaseMutator):
    """Replace arithmetic operators: + ↔ -, * ↔ /, // → /, % → *, ** → *.

    Also removes unary negation (-x → x). Covers AOR and UOI from the
    DeMillo/Lipton/Sayward operator set.
    """

    # COMPLETE over `ast.operator` -- all 13, measured against the grammar rather than curated.
    # The six below were absent entirely: not withheld, not declared, simply missing, so a target
    # using `@` or `<<` had a dimension no fault model covered and nothing said so. Each dual is
    # chosen to be BEHAVIOURALLY distinguishable rather than merely symmetric, because a swap that
    # is equivalent on its natural domain pads the unproven-equivalent bucket (issue #12).
    _BIN_SWAP: ClassVar[dict[type, type]] = {
        ast.Add: ast.Sub,
        ast.Sub: ast.Add,
        ast.Mult: ast.Div,
        ast.Div: ast.Mult,
        ast.FloorDiv: ast.Div,
        ast.Mod: ast.Mult,
        ast.Pow: ast.Mult,
        # matrix product vs elementwise -- differ for any non-trivial operands
        ast.MatMult: ast.Mult,
        # duals: differ for any nonzero shift of a nonzero value
        ast.LShift: ast.RShift,
        ast.RShift: ast.LShift,
        # duals: differ wherever the operands' bits differ
        ast.BitAnd: ast.BitOr,
        ast.BitOr: ast.BitAnd,
        # differs wherever both bits are SET, so it needs an overlap -- weaker than the pair
        # above by construction, and that is a property of xor, not a gap in the choice
        ast.BitXor: ast.BitOr,
    }

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        swapped = self._BIN_SWAP.get(type(node.op))
        # A swap that is crash-only BY TYPE (`'a' - 'b'`) is not a behavioral
        # question — skipping it is Monty Hall elimination, not sampling, and
        # it stops type-impossible mutants from padding the unproven-equivalent
        # bucket downstream (issue #12: 8 of 12 "modulo" residuals on a string
        # builder were this shape).
        if swapped and not _type_impossible_swap(node):
            if self.current == self.target:
                self._mark_applied(node)
                node.op = swapped()
            self._note(f"ARITHMETIC:{type(node.op).__name__}")
            self.current += 1
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        """Complete over the arithmetic `ast.unaryop` -- USub, Invert and UAdd.

        (`Not` is `_LogicalMutator`'s, which covers it along with And/Or.)

        REMOVAL for USub and Invert, a DUAL for UAdd, and the asymmetry is the point:

          -x -> x   and   ~x -> x   are never equivalent on their natural domain. `~x == -x - 1`,
          which equals `x` only at `x == -0.5`, so no integer input makes the mutant agree.

          +x -> x   WOULD be equivalent for every builtin numeric, so removal there generates a
          mutant nothing can ever kill -- padding the unproven-equivalent bucket that issue #12
          exists to shrink. `+x -> -x` is distinguishable for every nonzero input instead. The
          class's own rule is "provable cases only"; a dual that is provably equivalent is not one.
        """
        if self.applied:
            return self.generic_visit(node)
        if isinstance(node.op, (ast.USub, ast.Invert)):
            if self.current == self.target:
                self._mark_applied(node)
                return self.generic_visit(node.operand)
            self._note(f"ARITHMETIC:{type(node.op).__name__}")
            self.current += 1
        elif isinstance(node.op, ast.UAdd):
            if self.current == self.target:
                self._mark_applied(node)
                node.op = ast.USub()
            self._note("ARITHMETIC:UAdd")
            self.current += 1
        return self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        # Augmented assignment (x += 1) carries the same operator DOF as a
        # BinOp — swap it under the same table so `+=`/`*=`/… get pinned.
        if self.applied:
            return self.generic_visit(node)
        swapped = self._BIN_SWAP.get(type(node.op))
        if swapped:
            if self.current == self.target:
                self._mark_applied(node)
                node.op = swapped()
            self._note(f"ARITHMETIC:{type(node.op).__name__}")
            self.current += 1
        return self.generic_visit(node)


class _LogicalMutator(_BaseMutator):
    """Replace logical operators: and ↔ or; remove not.

    Covers COR (Conditional Operator Replacement) from the standard
    mutation operator set.
    """

    _BOOL_SWAP: ClassVar[dict[type, type]] = {
        ast.And: ast.Or,
        ast.Or: ast.And,
    }

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        swapped = self._BOOL_SWAP.get(type(node.op))
        if swapped:
            if self.current == self.target:
                self._mark_applied(node)
                node.op = swapped()
            self._note(f"LOGICAL:{type(node.op).__name__}")
            self.current += 1
        return self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if self.applied:
            return self.generic_visit(node)
        if isinstance(node.op, ast.Not):
            if self.current == self.target:
                self._mark_applied(node)
                return self.generic_visit(node.operand)
            self._note("LOGICAL:Not")
            self.current += 1
        return self.generic_visit(node)


def _deletable_stmt_ids(func_node: ast.AST) -> set[tuple[int, int]]:
    """The SOURCE POSITION ``(lineno, col_offset)`` of every statement in ``func_node``
    whose deletion cannot raise NameError.

    POSITIONS, NOT ``id()``. An ``id()`` is a memory address: it is unique per run and
    meaningless across runs, so this function's return value could never be asserted
    against. Detective made that concrete — it could prove 29 of its mutants killable and
    still write only ``assert _deletable_stmt_ids(...) == set()``, because the empty set
    is the one answer stable enough to pin; every input with a deletable statement was
    correctly dropped as non-deterministic. A function whose output cannot be written down
    cannot be specified, and no amount of test generation fixes that from the outside.
    A source position is stable across runs and identical in a ``deepcopy``, which is
    exactly the property the caller needs (see :class:`_StmtMutator`) — so nothing is
    lost and the contract becomes observable.

    STATEMENT DELETION (SDL) is the highest-value operator per the deletion-operator
    literature (Delamaro & Offutt): it is cheap, and it catches what operator-REPLACEMENT
    structurally cannot. Replacing an operator asks "is this operator right?"; deleting a
    statement asks "does this statement do anything the suite can see?" — the question a
    refactor most often gets wrong.

    Three shapes qualify, and the single rule behind them is "binds nothing new":

      * ``ast.Expr`` (a discarded-value call: ``log.info(x)``, ``items.append(y)``) —
        binds nothing, always deletable.
      * ``x[k] = v`` / ``x.attr = v`` — a Subscript/Attribute target binds NO name, so
        deletion is always safe. This is the ALIASING case: ``def f(cfg): cfg[k] = v``
        mutates a caller's object, and no other operator generates "drop that write" —
        STATE only ever targeted ``self.x``. A refactor that copies instead of aliasing
        passes every return-value assertion a suite has.
      * ``x = expr`` / ``x += expr`` where ``x`` is ALREADY bound — rebinding, not
        binding, so the name survives deletion with its earlier value. This is the
        ``total = abs(total)`` case.

    Excluded: a FIRST binding (``x = ...`` where ``x`` is new). Deleting it makes every
    later use a NameError — a mutant that always crashes is killed by any test that runs
    the line, so it measures reachability, not specification, and it inflates the
    universe with trivial kills. The prior implementation excluded ALL bound names for
    this reason; that is right for a first binding and wrong for a rebinding, which is
    exactly the case worth testing.

    Conservative on conditional binding: a name counts as bound only if it is a parameter
    or was bound by an EARLIER statement in the SAME block. So::

        if flag:
            x = 1
        x = 2      # NOT deletable — x is unbound when flag is False

    stays out of the universe rather than becoming a spurious crash-kill. The same rule
    means a rebinding inside a nested block is only seen when its first binding is in
    that block too — deliberately narrow, since proving otherwise needs flow analysis.
    """
    out: set[tuple[int, int]] = set()

    def _pos(stmt: ast.stmt) -> tuple[int, int]:
        return (getattr(stmt, "lineno", -1), getattr(stmt, "col_offset", -1))

    def _names(target: ast.AST) -> tuple[list[str], bool]:
        """(bound names, binds_nothing) for one assignment target."""
        if isinstance(target, ast.Name):
            return [target.id], False
        if isinstance(target, (ast.Subscript, ast.Attribute)):
            return [], True  # mutates an existing object; binds no name
        if isinstance(target, (ast.Tuple, ast.List)):
            names: list[str] = []
            nothing = True
            for el in target.elts:
                n, only_mut = _names(el)
                names.extend(n)
                nothing = nothing and only_mut
            return names, nothing and not names
        return [], False  # Starred and friends: don't reason, don't delete

    def _blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
        found: list[list[ast.stmt]] = []
        for attr in ("body", "orelse", "finalbody"):
            b = getattr(stmt, attr, None)
            if isinstance(b, list) and b:
                found.append(b)
        for handler in getattr(stmt, "handlers", []) or []:
            if getattr(handler, "body", None):
                found.append(handler.body)
        return found

    def _walk_block(stmts: list[ast.stmt], bound: set[str]) -> None:
        local = set(bound)
        for st in stmts:
            if isinstance(st, ast.Expr):
                if not isinstance(st.value, ast.Constant):
                    out.add(_pos(st))  # docstring / bare literal has no side effect
            elif isinstance(st, ast.AugAssign):
                # ``x += 1`` REQUIRES x to already exist, or the original itself raises.
                # So deletion is always safe regardless of what we can prove here.
                out.add(_pos(st))
            elif isinstance(st, (ast.Assign, ast.AnnAssign)):
                targets = st.targets if isinstance(st, ast.Assign) else [st.target]
                names: list[str] = []
                binds_nothing = True
                for t in targets:
                    n, only_mut = _names(t)
                    names.extend(n)
                    binds_nothing = binds_nothing and only_mut
                if getattr(st, "value", None) is None:
                    pass  # bare annotation (``x: int``) — no runtime effect to delete
                elif binds_nothing:
                    out.add(_pos(st))  # x[k]=v / x.attr=v — the aliasing case
                elif names and all(n in local for n in names):
                    out.add(_pos(st))  # rebinding — the SDL case
                local.update(names)
            # Nested blocks see the bindings established BEFORE them at this level.
            for block in _blocks(st):
                _walk_block(block, local)

    params: set[str] = set()
    args = getattr(func_node, "args", None)
    if args is not None:
        for a in (
            list(getattr(args, "posonlyargs", []))
            + list(args.args)
            + list(getattr(args, "kwonlyargs", []))
        ):
            params.add(a.arg)
        for extra in (args.vararg, args.kwarg):
            if extra is not None:
                params.add(extra.arg)
    _walk_block(list(getattr(func_node, "body", [])), params)
    return out


def _stmt_label(node: ast.stmt) -> str:
    """Dimension label for a deletable statement.

    Distinct side effects must be distinct greedy dimensions, so the label names WHAT is
    being dropped, not merely that something was: the callee for a call
    (``STMT:append``), the mutated container/attribute for a write (``STMT:cfg[]``,
    ``STMT:obj.attr``), the rebound name for a rebinding (``STMT:=total``). Collapsing
    these to one label would let greedy cover ``log.info(x)`` and call the dimension
    settled while ``items.append(y)`` on the next line goes untested.
    """
    if isinstance(node, ast.Expr):
        if isinstance(node.value, ast.Call):
            return _callee_name(node.value)
        return type(node.value).__name__
    if isinstance(node, ast.AugAssign):
        return f"aug:{_assign_target_label(node.target)}"
    if isinstance(node, ast.Assign):
        targets: list[ast.AST] = list(node.targets)
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        # `_deletable_stmt_ids` admits EXACTLY four statement kinds, and the two branches above
        # plus the two below `Expr`/`AugAssign` exhaust them — so this is unreachable while the
        # analysis and this labeller agree. It was written as `else: [node.target]` under a
        # `type: ignore[attr-defined]`, i.e. an acknowledgement that the type system could not
        # see the invariant, resolved by silencing the question rather than answering it. Every
        # other `ast.stmt` (`Return`, `If`, `Import`, …) has no `.target`, so the drift the class
        # docstring says cannot happen would surface as an AttributeError naming only `.target`,
        # 127 lines from the analysis that actually broke. Name the node instead.
        raise TypeError(
            f"_stmt_label: {type(node).__name__} is not a deletable statement kind"
        )
    return "=" + ",".join(_assign_target_label(t) for t in targets)


def _assign_target_label(target: ast.AST) -> str:
    """Stable name for an assignment target, used as its dimension key."""
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return f"{_assign_target_label(target.value)}.{target.attr}"
    if isinstance(target, ast.Subscript):
        return f"{_assign_target_label(target.value)}[]"
    if isinstance(target, (ast.Tuple, ast.List)):
        return "(" + ",".join(_assign_target_label(e) for e in target.elts) + ")"
    return type(target).__name__


class _StmtMutator(_BaseMutator):
    """Statement deletion (SDL) — replace a statement with ``pass`` and ask whether any
    test notices the side effect is gone.

    Targets exactly the statements :func:`_deletable_stmt_ids` proves cannot raise
    NameError when removed: discarded-value calls (``items.append(y)``), writes through
    an existing object (``cfg[k] = v``, ``obj.attr = v``), and rebindings
    (``total = abs(total)``, ``total += x``). See that function for why a FIRST binding
    is excluded and why conditional binding is treated conservatively.

    Deletability is derived from the tree this mutator is handed, not passed in: the
    engine visits a deepcopy of the function, so precomputed node ``id()``s from the
    original would not match. ``_count_stmt_target`` runs the SAME analysis, so the
    counter and the mutator cannot drift.
    """

    def __init__(self, target: int, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(target, *args, **kwargs)
        self._deletable: set[tuple[int, int]] | None = None

    def visit(self, node: ast.AST) -> ast.AST:
        # The first node handed to a run IS the function; analyse it once, here, so both
        # record mode and mutate mode see an identical target set in identical order.
        if self._deletable is None and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            self._deletable = _deletable_stmt_ids(node)
        return super().visit(node)

    def _consider(self, node: ast.stmt) -> ast.AST:
        # Keyed by SOURCE POSITION, not id(): this mutator visits a deepcopy, whose nodes
        # are different objects from the ones analysed but carry identical positions.
        # (An id() set happened to work here — the analysis ran on this same copy — but it
        # made the analysis's RETURN VALUE un-assertable, so the operator could not be
        # specified. Positions cost nothing and are observable.)
        pos = (getattr(node, "lineno", -1), getattr(node, "col_offset", -1))
        if self.applied or self._deletable is None or pos not in self._deletable:
            return node
        if self.current == self.target:
            self._mark_applied(node)
            return ast.Pass()
        self._note(f"STMT:{_stmt_label(node)}")
        self.current += 1
        return node

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        return self._consider(node)

    def visit_Assign(self, node: ast.Assign) -> ast.AST:
        return self._consider(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        return self._consider(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        return self._consider(node)


# The ENROLLED slice is return_sub alone, and that is a measured decision,
# not a smaller ambition. Measured on real repos before enrollment (the
# _DUALS discipline): return_sub costs +2.7% targets on Wesker's own package
# and +2.5% on Detective's — the wrong-live-out question, the highest-value
# reference fault for refactor verification. name_sub as implemented below
# (every eligible load × every visible candidate) costs +239% targets / +217%
# dimensions on Wesker and +205%/+165% on Detective — it TRIPLES the universe,
# the exact naive combinatorial explosion issue #10 forbids. The machinery
# stays implemented, record-countable, and tested (_DataflowMutator(mode=
# "name_sub")) so the next slice is a candidate-restraint design plus one
# tuple entry — but it does not enter the universe until a restraint brings
# its measured cost into curated-table territory.
_DATAFLOW_SUB_MODES = (("return_sub", "substitute returned reference"),)


def _dataflow_candidates(root: ast.AST) -> dict[int, tuple[str, str, tuple[str, ...]]]:
    """``id(Name-load node) → (sub_mode, original name, candidate names)`` for
    every reference the DATAFLOW family may substitute (issue #10).

    The behavioral question is "does this expression use the CORRECT available
    value?" — the wrong-reference fault class that preserves every operator
    and control-flow shape (``return x`` for ``return y``, the wrong helper
    input, a captured near-name). No other category can express it: SWAP owns
    argument ORDER and callable identity, VALUE owns constants; reference
    IDENTITY was outside the universe entirely.

    Conservatism rules, each in the direction that WITHHOLDS a dimension:

    * the candidate pool is parameters (positional/keyword; never ``*args`` /
      ``**kwargs``, whose shapes make crash noise) and plain single-name
      assignment targets — never imports, defs, classes, comprehension or
      loop targets;
    * a candidate must be bound BEFORE the load's enclosing statement, under
      ``_deletable_stmt_ids``'s narrow rule — a parameter, or an earlier
      statement in the SAME block; sibling and inner-block bindings never
      escape, so no substitution can manufacture an UnboundLocalError (a
      guaranteed-crash mutant measures reachability, not specification);
    * loads inside nested functions, lambdas, and comprehensions are skipped
      whole — their frames own their names, and shadowing across that
      boundary is exactly where a cheap analysis fabricates false dimensions;
    * the callee position of a call is skipped — callable identity belongs to
      SWAP's curated duals;
    * only loads whose OWN name is in the pool are substituted — ``math`` in
      ``math.floor`` is not a value that flows.

    One dimension per substitution QUESTION: the label ``DATAFLOW:x→y``
    deliberately collapses every site asking "is x distinguished from y" into
    one behavioral dimension, exactly as ``SWAP:<callee>`` collapses call
    sites — exhaustive mode still visits every site, DOF mode spends one
    mutant per question.
    """
    sites: dict[int, tuple[str, str, tuple[str, ...]]] = {}
    if not isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return sites

    pool: dict[str, None] = {}  # insertion-ordered set: signature, then binding order
    a = root.args
    for arg in a.posonlyargs + a.args + a.kwonlyargs:
        # A receiver is not a value that flows: `self.x = 0` asks an aliasing
        # question (`xs.x = 0`?) this slice does not own, and nearly every
        # receiver substitution is type-incompatible crash noise.
        if arg.arg not in ("self", "cls"):
            pool[arg.arg] = None

    def stmt_bindings(stmt: ast.stmt) -> list[str]:
        """Plain single-name targets this statement binds — the only binding
        shape that joins the candidate pool."""
        names: list[str] = []
        if isinstance(stmt, ast.Assign):
            names.extend(t.id for t in stmt.targets if isinstance(t, ast.Name))
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            if isinstance(stmt.target, ast.Name):
                names.append(stmt.target.id)
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            names.append(stmt.target.id)
        return names

    def collect_loads(expr: ast.AST, bound: dict[str, None]) -> None:
        """Register every eligible Name load reachable in ``expr`` without
        crossing a scope boundary; ``bound`` is the pool bound before the
        enclosing statement."""
        stack: list[ast.AST] = [expr]
        while stack:
            node = stack.pop()
            if isinstance(
                node,
                (
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.Lambda,
                    ast.ListComp,
                    ast.SetComp,
                    ast.DictComp,
                    ast.GeneratorExp,
                ),
            ):
                continue  # another frame's names — skipped whole
            if isinstance(node, ast.Call):
                # The callee is SWAP's question; arguments are ours.
                stack.extend(node.args)
                stack.extend(kw.value for kw in node.keywords)
                if isinstance(node.func, ast.Attribute):
                    stack.append(node.func.value)  # obj in obj.method(...) flows
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in bound:
                    cands = tuple(n for n in bound if n != node.id)
                    if cands:
                        sites[id(node)] = ("name_sub", node.id, cands)
                continue
            stack.extend(ast.iter_child_nodes(node))

    def walk_block(stmts: list[ast.stmt], bound_in: dict[str, None]) -> None:
        bound = dict(bound_in)
        for stmt in stmts:
            if isinstance(stmt, ast.Return):
                # return_sub owns the whole-Name return; its operand is not
                # additionally a name_sub site.
                if isinstance(stmt.value, ast.Name) and isinstance(
                    stmt.value.ctx, ast.Load
                ):
                    if stmt.value.id in bound:
                        cands = tuple(n for n in bound if n != stmt.value.id)
                        if cands:
                            sites[id(stmt.value)] = (
                                "return_sub",
                                stmt.value.id,
                                cands,
                            )
                elif stmt.value is not None:
                    collect_loads(stmt.value, bound)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                pass  # nested frame: neither its loads nor its bindings are ours
            else:
                # Loads anywhere in this statement's expressions see the
                # pool as bound BEFORE the statement (RHS evaluates first).
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        collect_loads(child, bound)
                # Inner blocks see this prefix; their bindings never escape.
                for field in ("body", "orelse", "finalbody"):
                    inner = getattr(stmt, field, None)
                    if inner and isinstance(inner[0], ast.stmt):
                        walk_block(inner, bound)
                for handler in getattr(stmt, "handlers", []):
                    walk_block(handler.body, bound)
            for name in stmt_bindings(stmt):
                bound[name] = None

    walk_block(root.body, pool)
    return sites


class _DataflowMutator(_BaseMutator):
    """Substitute one loaded reference for another visible, compatible one.

    Two sub-modes over one analysis (``_dataflow_candidates``): ``return_sub``
    rewrites ``return x`` to ``return y`` — the highest-value slice for
    refactor verification, where returning the wrong live-out is the classic
    extraction fault — and ``name_sub`` rewrites any other eligible load.
    The analysis is the single source of truth: record mode, target counting,
    and mutation all read the same site table, so none can drift.
    """

    def __init__(self, target_index: int = 0, mode: str = "return_sub"):
        super().__init__(target_index)
        self.mode = mode
        self._sites: dict[int, tuple[str, str, tuple[str, ...]]] | None = None

    def visit(self, node: ast.AST) -> ast.AST:
        if self._sites is None:
            self._sites = _dataflow_candidates(node)
        return super().visit(node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if self.applied or self._sites is None:
            return node
        entry = self._sites.get(id(node))
        if entry is None or entry[0] != self.mode:
            return node
        _mode, orig, candidates = entry
        tag = "return:" if self.mode == "return_sub" else ""
        for cand in candidates:
            selected = not self.applied and self.current == self.target
            self._note(f"DATAFLOW:{tag}{orig}→{cand}")
            self.current += 1
            if not selected:
                continue
            self._mark_applied(node)
            return ast.copy_location(ast.Name(id=cand, ctx=ast.Load()), node)
        return node


def _record_dataflow_dimensions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> list[str]:
    """Dimension keys for one DATAFLOW sub-mode, in transformer-visit order."""
    tree = copy.deepcopy(func_node)
    mutator = _DataflowMutator(-1, mode)
    mutator.keys = []
    mutator.visit(tree)
    return mutator.keys


def _count_dataflow_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> int:
    """Targets for one DATAFLOW sub-mode — counted by RUNNING the mutator in
    record mode, the same one-analysis rule as every other category."""
    return len(_record_dataflow_dimensions(func_node, mode))


def _generate_dataflow_mutants(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_per_category: int | None,
    greedy: bool = True,
    pass_index: int = 0,
) -> list[Mutant]:
    """Generate DATAFLOW mutants across the sub-modes (return + loaded refs).

    Mirrors ``_generate_exception_mutants``: independent sub-modes, each with
    its own target index space, each selected against its own budget.
    """
    mutants: list[Mutant] = []
    cat = MutationCategory.DATAFLOW

    for mode, desc in _DATAFLOW_SUB_MODES:
        all_keys = _record_dataflow_dimensions(func_node, mode)
        target_count = len(all_keys)
        keys = all_keys if greedy else []
        budget = (
            _live_dimension_count(keys)
            if max_per_category is None
            else max_per_category
        )
        limit = min(target_count, budget) if budget > 0 else target_count

        if greedy and budget > 0 and target_count > limit:
            selected = _select_greedy(keys, target_count, limit, pass_index)
        else:
            selected = list(range(limit))

        for i in selected:
            mutated_tree = copy.deepcopy(func_node)
            transformer = _DataflowMutator(i, mode)
            mutated_node = transformer.visit(mutated_tree)
            ast.fix_missing_locations(mutated_node)

            if transformer.applied:
                mid = _content_mutant_id(cat, mutated_node)
                mutants.append(
                    Mutant(
                        category=cat,
                        original_node=func_node,
                        mutated_node=mutated_node,
                        description=f"{mid}: {desc}",
                        location=getattr(func_node, "lineno", 0),
                        mutant_id=mid,
                        target_index=i,
                        mutated_line=transformer.mutated_lineno,
                        dimension=keys[i] if i < len(keys) else "",
                    )
                )

    return mutants


# ── Mutant Generation ─────────────────────────────────────────────


def _docstring_positions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[tuple[int, int]]:
    """Return (lineno, col_offset) of docstring Constant nodes in a function.

    A docstring is the first statement if it's ``Expr(Constant(str))``.
    We collect positions so that both counting and mutation can skip them
    using position-based identity (survives ``copy.deepcopy``).
    """
    positions: set[tuple[int, int]] = set()
    if (
        func_node.body
        and isinstance(func_node.body[0], ast.Expr)
        and isinstance(func_node.body[0].value, ast.Constant)
        and isinstance(func_node.body[0].value.value, str)
    ):
        ds = func_node.body[0].value
        positions.add((ds.lineno, ds.col_offset))
    return positions


def _walk_behavioral(node: ast.AST) -> Iterator[ast.AST]:
    """Walk an AST omitting inert annotation subtrees (Option A, Wesker#30)."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack.extend(reversed(current.decorator_list))
            stack.append(current.args)
            stack.extend(reversed(current.body))
        elif isinstance(current, ast.ClassDef):
            stack.extend(reversed(current.decorator_list))
            stack.extend(reversed(current.bases))
            stack.extend(reversed(current.keywords))
            stack.extend(reversed(current.body))
        elif isinstance(current, ast.arg):
            continue  # do not walk current.annotation
        elif isinstance(current, ast.AnnAssign):
            stack.append(current.target)
            if current.value is not None:
                stack.append(current.value)
        elif isinstance(current, getattr(ast, "TypeAlias", ())) and isinstance(
            current, ast.AST
        ):
            continue
        else:
            for field, val in ast.iter_fields(current):
                if field in ("annotation", "returns", "type_params", "type_comment"):
                    continue
                if isinstance(val, ast.AST):
                    stack.append(val)
                elif isinstance(val, list):
                    for item in reversed(val):
                        if isinstance(item, ast.AST):
                            stack.append(item)


def _count_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    category: MutationCategory,
    observed: frozenset[str] | None = None,
) -> int:
    """Count how many mutation targets exist for a category in a function.

    Every count derives from the SAME analysis the category's mutator runs —
    record mode for the single-transformer categories, the per-sub-mode
    recorders for STATE/EXCEPTION, ``_deletable_stmt_ids`` for STMT,
    ``_SwapMutator._alternatives`` for SWAP — so the counter and the
    transformer cannot drift. This function used to dispatch over a table of
    per-node counters that re-encoded each mutator's eligibility predicate by
    hand; a second copy of an eligibility predicate is a defect class here,
    not a style issue — issue #9 shipped a false ``✓ COMPLETE`` because SWAP's
    filter proxy answered a different question than the mutator. Dead
    dimensions (a site whose op has no swap) are counted, exactly as
    generation will see them.
    """
    # STMT deletability depends on what is bound BEFORE a statement, which no
    # per-node view can see. Same analysis the mutator runs.
    if category == MutationCategory.STMT:
        return len(_deletable_stmt_ids(func_node))
    # SWAP eligibility (unwrap) depends on statement position — derive from
    # _SwapMutator._alternatives over the same tree, so the count cannot drift
    # from the mutator's _note calls.
    if category == MutationCategory.SWAP:
        stmt_ids = _stmt_call_ids(func_node)
        bindings = _scope_bindings(func_node)
        return sum(
            len(_SwapMutator._alternatives(node, stmt_ids, bindings))
            for node in _walk_behavioral(func_node)
            if isinstance(node, ast.Call)
        )
    # (SWAP's WITHHELD counterpart is `count_swap_withheld` below — same walk, same plan.)
    # STATE and EXCEPTION carry independent sub-modes, each with its own
    # target index space; count them the way generation iterates them.
    if category == MutationCategory.STATE:
        return sum(
            _count_state_targets(func_node, mode) for mode, _desc in _STATE_SUB_MODES
        )
    if category == MutationCategory.EXCEPTION:
        return sum(
            _count_exception_targets(func_node, mode)
            for mode, _desc in _EXCEPTION_SUB_MODES
        )
    if category == MutationCategory.DATAFLOW:
        return sum(
            _count_dataflow_targets(func_node, mode)
            for mode, _desc in _DATAFLOW_SUB_MODES
        )
    # OUTPUT (μ⁻ Form A): independent sub-modes over return sites, same shape as EXCEPTION.
    if category == MutationCategory.OUTPUT:
        return (
            sum(
                _count_output_targets(func_node, mode)
                for mode, _desc in _output_sub_modes(observed)
            )
            # Form B: a generator's yields, or any other function's stale return and raise.
            + _count_output_wrapper_targets(func_node)
        )
    # Single-transformer categories: run the mutator in record mode and count
    # its notes. VALUE additionally needs docstring positions so documentation
    # constants stay out of the universe.
    ds_pos = (
        _docstring_positions(func_node) if category == MutationCategory.VALUE else None
    )
    return len(_record_dimensions(func_node, category, ds_pos))


def count_swap_withheld(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> int:
    """Argument-order questions the per-call-site budget did not ask, across a whole function.

    The WITHHELD counterpart to :func:`_count_targets`'s SWAP branch, over the SAME walk and the
    same :func:`swap_plan`, so what generation skipped and what the census reports are one number
    derived once. "Never asked" is a different fact from "asked, and no distinguishing input was
    found": both may request an input from the reader, neither is a failure, and neither may be
    read as verified. Reporting zero here while the budget silently bound would make a narrowed
    universe indistinguishable from a complete one.
    """
    return sum(
        _SwapMutator._withheld(node)
        for node in _walk_behavioral(func_node)
        if isinstance(node, ast.Call)
    )


def _is_self_assign(target: ast.AST) -> TypeGuard[ast.Attribute]:
    """True exactly for a ``self.x`` write target. A TypeGuard so the caller
    keeps the ``ast.Attribute`` narrowing (``target.attr``) the inline
    isinstance chain used to provide."""
    return (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "self"
    )


def _content_mutant_id(category: MutationCategory, mutated_node: ast.AST) -> str:
    """A content-addressed, invocation-stable mutant id.

    A short hash of the mutation's CONTENT — the mutated function's AST including source
    locations — so the SAME mutation gets the SAME id in every mode, pass, and process.
    Positional ``CATEGORY_i`` ids drift because greedy/fast passes emit different index
    subsets, and the index carries no meaning; the content id does not drift, which is what
    makes a cross-invocation reference to "this mutant" (the audit→flag handoff) resolvable.
    """
    content = ast.dump(mutated_node, include_attributes=True)
    digest = hashlib.sha1(content.encode("utf-8"), usedforsecurity=False).hexdigest()[
        :8
    ]
    return f"{category.value}_{digest}"


def _mutant_module(mutated_node: ast.AST) -> ast.Module:
    """Wrap a mutant's function definition in a compilable module.

    ``Mutant.mutated_node`` is declared ``ast.AST`` because it is whatever the transformer
    returned; every producer hands back the visited ``FunctionDef``, so it is a statement in
    practice, and ``ast.Module(body=...)`` requires exactly that. Both construction sites carried
    ``# type: ignore[list-item]`` — the SAME silenced question written twice, which is how two
    call sites drift into two behaviours. One owner asks it once, and a violation names the node
    it was handed instead of failing inside ``compile``.
    """
    if not isinstance(mutated_node, ast.stmt):
        raise TypeError(
            f"a mutant body must be a statement, got {type(mutated_node).__name__}"
        )
    return ast.Module(body=[mutated_node], type_ignores=[])


def _generate_state_mutants(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_per_category: int | None,
    greedy: bool = True,
    pass_index: int = 0,
) -> list[Mutant]:
    """Generate STATE mutants across the sub-modes (assign + return + loop flow).

    STATE has independent sub-modes with separate target indices:
    - remove_assign: replaces ``self.x = expr`` with ``pass``
    - return_none: replaces ``return expr`` with ``return None``
    - loop_flow: swaps ``break`` ↔ ``continue``

    Each sub-mode gets its own target count and transformer pass so that
    target indices align correctly with what the transformer visits. The
    target count IS the record run's note count — one analysis, so the count
    and the visit order cannot disagree. Under ``greedy`` the assign sub-mode
    is ordered by distinct attribute (its behavioral dimension) so a budget
    spreads across state fields before repeating one; both sub-modes are
    always represented (they are two distinct dimensions the greedy never
    collapses).
    """
    mutants: list[Mutant] = []
    cat = MutationCategory.STATE

    for mode, desc in _STATE_SUB_MODES:
        all_keys = _record_state_dimensions(func_node, mode)
        target_count = len(all_keys)
        # Greedy selection consumes the keys; the non-greedy path never did,
        # and keeps its historical empty list so mutant.dimension stays "".
        keys = all_keys if greedy else []
        # Each sub-mode is selected against its own budget; in DOF mode that is
        # the sub-mode's own degrees of freedom (distinct state fields, or the
        # single return_none dimension).
        budget = (
            _live_dimension_count(keys)
            if max_per_category is None
            else max_per_category
        )
        limit = min(target_count, budget) if budget > 0 else target_count

        if greedy and budget > 0 and target_count > limit:
            selected = _select_greedy(keys, target_count, limit, pass_index)
        else:
            selected = list(range(limit))

        for i in selected:
            mutated_tree = copy.deepcopy(func_node)
            transformer = _StateMutator(i, mode)
            mutated_node = transformer.visit(mutated_tree)
            ast.fix_missing_locations(mutated_node)

            if transformer.applied:
                mid = _content_mutant_id(cat, mutated_node)
                mutants.append(
                    Mutant(
                        category=cat,
                        original_node=func_node,
                        mutated_node=mutated_node,
                        description=f"{mid}: {desc}",
                        location=getattr(func_node, "lineno", 0),
                        mutant_id=mid,
                        target_index=i,
                        mutated_line=transformer.mutated_lineno,
                        dimension=keys[i] if i < len(keys) else "",
                    )
                )

    return mutants


# ── Behavioral-Dimension Coverage (Layer 2, greedy submodular) ───
#
# A mutant is an unconstrained *behavioral degree of freedom* (§2.1 of the SSL
# homology: surviving mutant ↔ candidate reading). The behavioral *dimension* it
# probes is (category, construct-kind) — e.g. ``BOUNDARY:Lt``, ``ARITHMETIC:Add``.
# The set-cover value f(S) = |dimensions covered by S| is monotone submodular
# (proofs/coverage_submodular.lean), so greedily selecting mutants by marginal
# coverage κ = |cover(v) \ cover(S)| — which is antitone (marginal_antitone.lean)
# — reaches ≥(1−1/e) of the optimally-coverable dimension set within any budget
# k (greedy_coverage_bound.lean). This replaces seeded random sampling: instead
# of "((n−k)/n)^K probability we missed a survivor," we *select* the provably
# near-optimal covering set. Multi-pass slicing (pass p takes window
# [p·k, (p+1)·k) of the greedy order) makes cross-pass accrual the gap-contraction
# the bound is stated over.

_DEAD_DIM = "\x00dead"  # sentinel: a candidate site that yields no mutant


def _is_dead(dim_key: str) -> bool:
    return dim_key == _DEAD_DIM


def _scope_bindings(root: ast.AST) -> dict[str, str]:
    """Provenance of every name the analyzed function's OWN scope binds (issue #5,
    second round): ``"shadow"`` for params/assignments/def/class names — the user's
    object, whose dual the curated table never promised — and ``"import:<module>"``
    for import bindings, which RESOLVE: ``from math import floor`` is the curated
    callee however it is spelled, ``from custom import min`` is not, and
    ``import numpy as math`` makes the literal spelling ``math.floor`` a lie.

    Own scope only: a nested function's parameters and locals bind ITS frame, so
    ``def g(min): ...`` must not suppress the outer builtin ``min``'s dual — only the
    nested def's NAME binds here. Comprehension targets are counted as shadows
    (over-approximate: can only withhold a dimension, never fabricate one)."""
    bindings: dict[str, str] = {}

    def bind_params(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        a = fn.args
        for x in a.posonlyargs + a.args + a.kwonlyargs:
            bindings[x.arg] = "shadow"
        if a.vararg:
            bindings[a.vararg.arg] = "shadow"
        if a.kwarg:
            bindings[a.kwarg.arg] = "shadow"

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name] = "shadow"
            return  # a nested scope's params/locals bind ITS frame, not this one
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                module = (
                    node.module
                    if isinstance(node, ast.ImportFrom)
                    else alias.name.split(".")[0]
                )
                bindings[bound] = f"import:{module or '?'}"
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id] = "shadow"
        for child in ast.iter_child_nodes(node):
            visit(child)

    if isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef)):
        bind_params(root)
        for stmt in root.body:
            visit(stmt)
    else:
        for child in ast.iter_child_nodes(root):
            visit(child)
    return bindings


def _callee_name(node: ast.Call) -> str:
    """Best-effort callable name for SWAP dimension keys."""
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return "call"


def _isinstance_type_name(node: ast.Call) -> str:
    """Type-argument name of an ``isinstance(x, T)`` call for TYPE dimension keys."""
    if len(node.args) >= 2:
        t = node.args[1]
        if isinstance(t, ast.Name):
            return t.id
        if isinstance(t, ast.Attribute):
            return t.attr
        if isinstance(t, ast.Tuple):
            names = [e.id for e in t.elts if isinstance(e, ast.Name)]
            return "+".join(names) if names else "tuple"
    return "type"


# Record-mode mutator factory per category (STATE is handled separately by
# _generate_state_mutants / _record_state_dimensions). Dispatch table keeps
# _record_dimensions a flat regime-A function rather than a 6-way branch.
_RECORD_MUTATOR_FACTORIES: dict[
    MutationCategory, Callable[[set[tuple[int, int]] | None], _BaseMutator]
] = {
    MutationCategory.VALUE: lambda ds: _ValueMutator(-1, ds),
    MutationCategory.BOUNDARY: lambda ds: _BoundaryMutator(-1),
    MutationCategory.ARITHMETIC: lambda ds: _ArithmeticMutator(-1),
    MutationCategory.LOGICAL: lambda ds: _LogicalMutator(-1),
    MutationCategory.SWAP: lambda ds: _SwapMutator(-1),
    MutationCategory.TYPE: lambda ds: _TypeMutator(-1),
    MutationCategory.STMT: lambda ds: _StmtMutator(-1),
}


def _record_dimensions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    category: MutationCategory,
    docstring_positions: set[tuple[int, int]] | None = None,
) -> list[str]:
    """Behavioral dimension of each target index, in transformer-visit order.

    Runs the *actual* category mutator in record mode (``target_index=-1`` so
    nothing applies) over a copy of the tree; each mutator notes one key per
    candidate site at the same point it would increment its index counter, so
    ``keys[i]`` is guaranteed to be the dimension of target ``i``. STATE is
    generated by ``_generate_state_mutants`` and recorded via
    ``_record_state_dimensions`` instead.
    """
    factory = _RECORD_MUTATOR_FACTORIES.get(category)
    if factory is None:
        return []
    mutator = factory(docstring_positions)
    mutator.keys = []
    mutator.visit(copy.deepcopy(func_node))
    return mutator.keys


def _record_state_dimensions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> list[str]:
    """Dimension keys for one STATE sub-mode, in transformer-visit order."""
    tree = copy.deepcopy(func_node)
    mutator = _StateMutator(-1, mode)
    mutator.keys = []
    mutator.visit(tree)
    return mutator.keys


_STATE_SUB_MODES = (
    ("remove_assign", "remove state assignment"),
    ("return_none", "replace return with None"),
    ("loop_flow", "swap break/continue"),
)


def _count_state_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> int:
    """Targets for one STATE sub-mode. Counted by RUNNING the mutator in record
    mode — the same one-analysis rule as ``_count_exception_targets``, so the
    counter and the transformer cannot drift."""
    return len(_record_state_dimensions(func_node, mode))


def _record_exception_dimensions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> list[str]:
    """Dimension keys for one EXCEPTION sub-mode, in transformer-visit order."""
    tree = copy.deepcopy(func_node)
    mutator = _ExceptionMutator(-1, mode)
    mutator.keys = []
    mutator.visit(tree)
    return mutator.keys


def _count_exception_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> int:
    """Targets for one EXCEPTION sub-mode. Counted by RUNNING the mutator in record
    mode, so the counter and the transformer cannot drift — the skip rules (a bare
    ``raise``, an already-``pass`` handler, an untyped ``except:``) live in one place."""
    return len(_record_exception_dimensions(func_node, mode))


_EXCEPTION_SUB_MODES = (
    ("raise_type", "replace raised exception type"),
    ("handler_swallow", "swallow exception handler body"),
    ("handler_broaden", "widen caught exception type"),
)

# μ⁻ Form A — the always-applicable output perturbations (the independence pair + existence).
_OUTPUT_SUB_MODES = (
    ("return_none", "return value -> None (does any test pin that the output exists?)"),
    ("return_const", "return value -> 0 (does the output depend on the input?)"),
    (
        "return_identity",
        "return value -> first argument (is the output a non-trivial transform?)",
    ),
)

# μ⁻ Fork 2 — the type-conditional output perturbations, keyed by observed codomain type name.
# Emitted ONLY where every OBSERVED return type is applicable, so each is applied only where it
# cannot raise (the type-directed AST in _OutputMutator._perturbed). Which modes a run measures is
# decided by its observed codomain, which the certificate names as its observing set, so the static
# census stays Fork-1. The TABLE itself is part of the two-sign policy manifest: adding, removing or
# retyping a mode moves the two-sign policy id, since the same observed codomain then asks different
# questions.
_OUTPUT_TYPE_CONDITIONAL = (
    (
        "return_negate",
        "return value -> its negation (is the sign load-bearing?)",
        frozenset({"int", "float"}),
    ),
    (
        "return_abs",
        "return value -> its absolute value (can the output be negative?)",
        frozenset({"int", "float"}),
    ),
    (
        "return_nan",
        "return value -> NaN (must the output be a finite number?)",
        frozenset({"float"}),
    ),
    (
        "return_empty",
        "return value -> the type's empty (is length/content load-bearing?)",
        frozenset({"str", "bytes", "list", "tuple", "dict", "set", "frozenset"}),
    ),
    (
        "return_reorder",
        "return value -> reversed (is order load-bearing?)",
        frozenset({"list", "tuple"}),
    ),
    # The rest of Def. 11.8's Form A operators, each rewritten from _OUTPUT_TEMPLATES. Appended,
    # never interleaved, so the modes above keep their order, ids and diffs.
    (
        "return_zero_of",
        "return value -> the type's zero (is the output not trivially zero?)",
        frozenset({"float", "complex", "Decimal", "Fraction"}),
    ),
    (
        "return_type",
        "return value -> the same value as another type (is the output type load-bearing?)",
        frozenset({"str", "bytes", "bool", "int", "float"}),
    ),
    (
        "return_not",
        "return value -> its logical negation (is the boolean load-bearing?)",
        frozenset({"bool"}),
    ),
    (
        "return_true",
        "return value -> True (must the predicate not be constantly true?)",
        frozenset({"bool"}),
    ),
    (
        "return_false",
        "return value -> False (must the predicate not be constantly false?)",
        frozenset({"bool"}),
    ),
    (
        "return_plus_one",
        "return value -> plus one (is the exact value pinned?)",
        frozenset({"int", "float"}),
    ),
    (
        "return_minus_one",
        "return value -> minus one (is the exact value pinned?)",
        frozenset({"int", "float"}),
    ),
    (
        "return_next_up",
        "return value -> the next float up (is the exact real value pinned?)",
        frozenset({"float"}),
    ),
    (
        "return_next_down",
        "return value -> the next float down (is the exact real value pinned?)",
        frozenset({"float"}),
    ),
    (
        "return_scale",
        "return value -> doubled (are magnitude and units load-bearing?)",
        frozenset({"int", "float"}),
    ),
    (
        "return_round",
        "return value -> rounded to a whole number (is the precision load-bearing?)",
        frozenset({"float"}),
    ),
    (
        "return_inf",
        "return value -> infinity (must the output be bounded?)",
        frozenset({"float"}),
    ),
    (
        "return_truncate",
        "return value -> its last character dropped (is the full content load-bearing?)",
        frozenset({"str", "bytes"}),
    ),
    (
        "return_swapcase",
        "return value -> its case swapped (is the case load-bearing?)",
        frozenset({"str", "bytes"}),
    ),
    (
        "return_pad",
        "return value -> a trailing space appended (is the whitespace load-bearing?)",
        frozenset({"str"}),
    ),
    (
        "return_reverse",
        "return value -> its characters reversed (is the character order load-bearing?)",
        frozenset({"str", "bytes"}),
    ),
    (
        "return_drop",
        "return value -> one element dropped (are cardinality and every element load-bearing?)",
        frozenset({"list", "tuple", "set", "frozenset", "dict"}),
    ),
    (
        "return_duplicate",
        "return value -> its last element repeated (is multiplicity load-bearing?)",
        frozenset({"list", "tuple"}),
    ),
    (
        "return_singleton",
        "return value -> a single element (is the cardinality load-bearing?)",
        frozenset({"list", "tuple", "set", "frozenset"}),
    ),
    (
        "return_ctype",
        "return value -> the sibling container type (is the container's contract load-bearing?)",
        frozenset({"list", "tuple", "set", "frozenset"}),
    ),
    (
        "return_field_default",
        "return value -> its last field set to None (is each field's value load-bearing?)",
        frozenset({"dict"}),
    ),
    (
        "return_sortbreak",
        "return value -> its first two elements transposed (is sortedness load-bearing?)",
        frozenset({"list", "tuple"}),
    ),
    (
        "return_adjacent",
        "return value -> the adjacent moment (is the exact position in the order load-bearing?)",
        frozenset({"date", "datetime", "timedelta"}),
    ),
)


def output_mode_applies(observed: frozenset[str], applicable: frozenset[str]) -> bool:
    """Whether a type-conditional μ⁻ OUTPUT perturbation is APPLICABLE to an observed return set
    (Def. 11.10/Prop. 11.11, pure — pinned).

    Fork 2 rewrites the return SITE STATICALLY — `return X` -> `return -X` fires on every branch — so a
    perturbation is only sound if it applies to EVERY observed return, not merely to one. The engine used
    `observed & types` (any-intersection), which for a heterogeneous return like `int | str` generated
    `return_negate` off the `int` and then raised on the `str` branch: the mis-typed perturbation Def. 7.3
    calls a source-(b) `undefined`. Requiring `observed <= applicable` (every observed type applicable)
    makes Fork 2 "sound by restriction" as the paper claims — the perturbation is never generated where it
    could raise, so no `undefined` ever arises. A heterogeneous return simply forgoes the type-conditional
    perturbation (the honest Fork-1-style restriction), never a crash-scored phantom value gap.

    Empty ``observed`` (nothing harvested / an unobservable return) is NOT applicable to any
    type-conditional mode — only the always-applicable Fork-1 set is emitted there, handled by the caller.
    """
    return bool(observed) and observed <= applicable


def _output_sub_modes(
    observed: frozenset[str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """The OUTPUT sub-mode list — the SINGLE SOURCE for both counting and generation, so
    count == generation by construction (the issue-#9 invariant) whatever ``observed`` is.

    ``observed`` is the set of return-type names harvested from a baseline run (μ⁻ Fork 2). With it,
    the type-conditional perturbations whose type is present are appended; without it (the static
    census, or an unobservable return) only the always-applicable Fork-1 set is returned.
    """
    modes = list(_OUTPUT_SUB_MODES)
    if observed:
        modes.extend(
            (name, desc)
            for name, desc, types in _OUTPUT_TYPE_CONDITIONAL
            if output_mode_applies(observed, types)
        )
    return tuple(modes)


# μ⁻ Form B — perturbations of an output the return-site rewrite cannot reach (Def. 11.6), delivered
# by the runtime in `Wesker.mu_minus`. Generators: the yielded SEQUENCE. One mutant per sub-mode; the
# perturbation is a pure iterator transform, so it never raises.
_OUTPUT_YIELD_SUB_MODES = (
    (
        "yield_truncate",
        "yielded sequence -> drop the last item (is the final yield pinned?)",
    ),
    (
        "yield_drop_first",
        "yielded sequence -> drop the first item (is the first yield pinned?)",
    ),
    (
        "yield_duplicate_last",
        "yielded sequence -> repeat the last item (is multiplicity pinned?)",
    ),
    (
        "yield_empty",
        "yielded sequence -> nothing (does any test pin that it yields at all?)",
    ),
)

# Every other function: its return across CALLS (stale), and its raise (swallow). Neither is a
# property of one return site, which is why Form A cannot express them (Def. 11.8 (i), (viii)).
_OUTPUT_CALL_SUB_MODES = (
    (
        "return_stale",
        "return value -> the previous call's return (is the output a pure function of this call?)",
    ),
    (
        "raise_swallow",
        "a raise -> swallowed, returning None (is the raise-versus-return contract pinned?)",
    ),
)

_GENERATOR_MATERIALIZE_CAP = GENERATOR_MATERIALIZE_CAP

# The Form B decorator a mutant applies innermost. Reached through `__import__` with a fromlist, which
# returns the submodule itself, so no name the target binds can redirect it.
_FORM_B_DECORATOR = (
    '__import__("Wesker.mu_minus", fromlist=["form_b"]).form_b({mode!r})'
)


def _has_own_yield(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the function's OWN body yields — its codomain is the yielded sequence. A yield
    inside a NESTED def/lambda is that scope's, not this function's, so nested scopes are not
    descended into."""
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue  # a nested scope's yields are not this function's codomain
        stack.extend(ast.iter_child_nodes(n))
    return False


def _has_own_raise(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the function's OWN body contains a ``raise``, re-raises included. A raise in a
    nested def, lambda or class body belongs to that scope's contract, not this function's."""
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Raise):
            return True
        if isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return False


def form_b_output_modes(is_generator: bool, has_own_raise: bool) -> tuple[str, ...]:
    """Which μ⁻ Form B perturbations a target's codomain admits (#44, pure — pinned).

    Split out because the answer is read off two facts of the function's OWN body, and generation and
    the census must read the same answer, or count == generation (#9) breaks for Form B alone:

    * a generator delivers its output as a yielded sequence, so it gets the four yield modes. Its
      return value is the generator object, about which stale and swallow ask nothing;
    * any other function delivers a return value, so it gets ``return_stale`` (is the output a pure
      function of THIS call, with no leaked state?) and, when its own body raises, ``raise_swallow``
      (is the raise-versus-return contract pinned?). A function that never raises has no such
      contract to swallow; a raise reaching it from a callee is that callee's contract.
    """
    if is_generator:
        return tuple(mode for mode, _desc in _OUTPUT_YIELD_SUB_MODES)
    if has_own_raise:
        return ("return_stale", "raise_swallow")
    return ("return_stale",)


def _form_b_node(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """A copy of the target's own definition carrying the Form B decorator INNERMOST.

    Innermost, so the target's own decorators wrap the perturbed function exactly as they wrap the
    real one: ``classmethod`` binds ``cls`` once, and ``property`` and ``lru_cache`` see the
    perturbation. The decorator takes the ``def`` line's position, which is the mutant's line."""
    node = copy.deepcopy(func_node)
    deco = ast.parse(_FORM_B_DECORATOR.format(mode=mode), mode="eval").body
    for n in ast.walk(deco):
        if "lineno" in n._attributes:
            n.lineno = n.end_lineno = func_node.lineno
            n.col_offset = n.end_col_offset = func_node.col_offset
    node.decorator_list = [*node.decorator_list, deco]
    return node


def _wrapper_callee(original: Callable[..., Any]) -> Callable[..., Any]:
    """The function a runtime wrapper must call. A classmethod reached through its class arrives
    BOUND; calling it with the ``cls`` the installed wrapper is handed would bind ``cls`` twice and
    raise a TypeError that reads as a crash kill. Peeled to the function, it is bound once."""
    return original.__func__ if isinstance(original, types.MethodType) else original


def _make_generator_wrapper(
    mode: str,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """A factory ``original -> wrapped`` for one yield mode: ``Wesker.mu_minus.form_b`` applied to
    the live original. Returned from generation and CALLED by ``evaluate_mutant`` in process; an
    isolated worker builds the same perturbation from :func:`isolated_mutant_node` instead."""

    def factory(original: Callable[..., Any]) -> Callable[..., Any]:
        return form_b(mode)(_wrapper_callee(original))

    return factory


def _generate_output_wrappers(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[Mutant]:
    """μ⁻ Form B mutants: one per mode :func:`form_b_output_modes` admits.

    A yield mode keeps the representation its ids were minted under: a per-mode SYNTHETIC marker
    (never compiled; it makes the content id and diff distinct) and a ``wrapper_factory`` that
    ``evaluate_mutant`` calls on the live original. Its isolated twin is :func:`isolated_mutant_node`.
    A call mode (stale, swallow) is the target's own definition with the Form B decorator applied
    (:func:`_form_b_node`): ordinary source, which every evaluator builds the same way."""
    cat = MutationCategory.OUTPUT
    lineno = getattr(func_node, "lineno", 0)
    is_generator = _has_own_yield(func_node)
    descriptions = dict(_OUTPUT_YIELD_SUB_MODES + _OUTPUT_CALL_SUB_MODES)
    mutants: list[Mutant] = []
    for mode in form_b_output_modes(is_generator, _has_own_raise(func_node)):
        if is_generator:
            node: ast.AST = ast.Expr(
                value=ast.Constant(value=f"WRAPPER:{mode}:{lineno}")
            )
            ast.fix_missing_locations(node)
            factory = _make_generator_wrapper(mode)
        else:
            node, factory = _form_b_node(func_node, mode), None
        mid = _content_mutant_id(cat, node)
        mutants.append(
            Mutant(
                category=cat,
                original_node=func_node,
                mutated_node=node,
                description=f"{mid}: {descriptions[mode]}",
                location=lineno,
                mutant_id=mid,
                target_index=0,
                mutated_line=lineno,
                dimension=f"OUTPUT:{mode}:{lineno}",
                wrapper_factory=factory,
                operator=operator_of(mode),
                mode=mode,
            )
        )
    return mutants


def _count_output_wrapper_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> int:
    """Form B OUTPUT targets: the modes :func:`form_b_output_modes` admits, read off the same two
    facts generation reads, so count == generation."""
    return len(
        form_b_output_modes(_has_own_yield(func_node), _has_own_raise(func_node))
    )


def isolated_mutant_node(mutant: Mutant) -> ast.AST:
    """The node an isolated worker compiles for ``mutant``: its ``mutated_node``, except for a yield
    wrapper.

    A yield wrapper's node is a marker string that defines nothing. The worker compiles source alone,
    finds no definition, and installs the ORIGINAL function from the module namespace as the
    "mutant". Measured: all four yield mutants of a three-test generator survived under
    ``--isolated`` while the in-process run killed them. Every isolated verdict on them was a false
    survivor. Its isolated twin is the decorated definition, the same ``form_b`` perturbation the
    in-process factory builds, so the two observations measure one mutant."""
    mode = mutant.mode
    if mutant.wrapper_factory is not None and mode in YIELD_MODES:
        original = mutant.original_node
        if isinstance(original, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return _form_b_node(original, mode)
    return mutant.mutated_node


def _record_output_dimensions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> list[str]:
    """Dimension keys for one OUTPUT (μ⁻) sub-mode, in transformer-visit order."""
    tree = copy.deepcopy(func_node)
    mutator = _OutputMutator(-1, mode)
    mutator.keys = []
    mutator.visit(tree)
    return mutator.keys


def _count_output_targets(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef, mode: str
) -> int:
    """Targets for one OUTPUT sub-mode. Counted by RUNNING the mutator in record mode, so the
    counter and the transformer cannot drift — the no-op and eligibility skips live in exactly
    one place (``_OutputMutator._perturbed``)."""
    return len(_record_output_dimensions(func_node, mode))


def _generate_output_perturbations(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_per_category: int | None,
    greedy: bool = True,
    pass_index: int = 0,
    observed: frozenset[str] | None = None,
) -> list[Mutant]:
    """Generate OUTPUT (μ⁻ Form A) perturbations across all sub-modes.

    Same shape as :func:`_generate_exception_mutants`: each sub-mode has its own target index
    space and budget, so a function with no eligible identity target spends nothing on
    ``return_identity``. Each perturbation is an ordinary :class:`Mutant` carrying a real
    ``mutated_node`` (a rewritten return), so it flows through the shared evaluate/score/cover
    pipeline unchanged.
    """
    mutants: list[Mutant] = []
    cat = MutationCategory.OUTPUT

    for mode, desc in _output_sub_modes(observed):
        keys = _record_output_dimensions(func_node, mode) if greedy else []
        target_count = len(keys) if greedy else _count_output_targets(func_node, mode)
        budget = (
            _live_dimension_count(keys)
            if max_per_category is None
            else max_per_category
        )
        limit = min(target_count, budget) if budget > 0 else target_count

        if greedy and budget > 0 and target_count > limit:
            selected = _select_greedy(keys, target_count, limit, pass_index)
        else:
            selected = list(range(limit))

        for i in selected:
            mutated_tree = copy.deepcopy(func_node)
            transformer = _OutputMutator(i, mode)
            mutated_node = transformer.visit(mutated_tree)
            ast.fix_missing_locations(mutated_node)

            if transformer.applied:
                mid = _content_mutant_id(cat, mutated_node)
                mutants.append(
                    Mutant(
                        category=cat,
                        original_node=func_node,
                        mutated_node=mutated_node,
                        description=f"{mid}: {desc}",
                        location=getattr(func_node, "lineno", 0),
                        mutant_id=mid,
                        target_index=i,
                        mutated_line=transformer.mutated_lineno,
                        dimension=keys[i] if i < len(keys) else "",
                        operator=operator_of(mode),
                        mode=mode,
                    )
                )

    return mutants


def _generate_exception_mutants(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_per_category: int | None,
    greedy: bool = True,
    pass_index: int = 0,
) -> list[Mutant]:
    """Generate EXCEPTION mutants across all three sub-modes.

    Same shape as :func:`_generate_state_mutants`: each sub-mode has its OWN target
    index space and its own budget, because a shared index would misalign against the
    transformer (mode ``handler_swallow`` visiting target 3 is a different statement
    from mode ``raise_type`` visiting target 3). In DOF mode each sub-mode's budget is
    its own degrees of freedom, so a function that raises but catches nothing spends
    nothing on handler modes: they count zero and contribute nothing.
    """
    mutants: list[Mutant] = []
    cat = MutationCategory.EXCEPTION

    for mode, desc in _EXCEPTION_SUB_MODES:
        keys = _record_exception_dimensions(func_node, mode) if greedy else []
        target_count = (
            len(keys) if greedy else _count_exception_targets(func_node, mode)
        )
        budget = (
            _live_dimension_count(keys)
            if max_per_category is None
            else max_per_category
        )
        limit = min(target_count, budget) if budget > 0 else target_count

        if greedy and budget > 0 and target_count > limit:
            selected = _select_greedy(keys, target_count, limit, pass_index)
        else:
            selected = list(range(limit))

        for i in selected:
            mutated_tree = copy.deepcopy(func_node)
            transformer = _ExceptionMutator(i, mode)
            mutated_node = transformer.visit(mutated_tree)
            ast.fix_missing_locations(mutated_node)

            if transformer.applied:
                mid = _content_mutant_id(cat, mutated_node)
                mutants.append(
                    Mutant(
                        category=cat,
                        original_node=func_node,
                        mutated_node=mutated_node,
                        description=f"{mid}: {desc}",
                        location=getattr(func_node, "lineno", 0),
                        mutant_id=mid,
                        target_index=i,
                        mutated_line=transformer.mutated_lineno,
                        dimension=keys[i] if i < len(keys) else "",
                    )
                )

    return mutants


def _live_dimension_count(keys: list[str]) -> int:
    """Distinct behavioral dimensions among candidate sites (dead sites excluded)."""
    return len({k for k in keys if not _is_dead(k)})


@dataclass(frozen=True)
class PendingPersist:
    """The cells ONE partial baseline build would have written to the persistent trace cache, held
    back because the caller batches persistence (``build_session_baseline(persist=False)``).

    The item-incremental widen builds one test per micro-batch, and each build used to write the
    WHOLE cache — every prior cell plus its own — twice (a checkpoint and a final save, each a full
    ``json.dump`` + fsync of the file). Measured: at 1,600 traced tests one save is ~96 ms, so a
    suite-scale widen spent ~5 minutes rewriting an unchanged file, O(n²) in the widen's length.
    Carried on the returned :class:`SessionBaseline` as ``pending_persist`` and merged by
    :meth:`LazySessionBaseline.flush` into ONE save when the widen ends. Only THIS build's fresh
    cells and outcomes — never a prior run's — so a flush can only add to what is on disk; a run
    killed mid-widen loses this widen's cells and nothing else.
    """

    entries: dict[str, dict[str, Any]]
    failing: tuple[str, ...]
    inert: tuple[str, ...]
    outcomes: tuple[str, ...]
    outcome_fps: dict[str, str]
    ids: frozenset[str]
    #: Each measured TestId's TYPED baseline outcome (#17), persisted beside `failing`/`inert` so a
    #: warm build can reuse it without re-admitting a skipped test as green.
    outcome_status: dict[str, str] = field(default_factory=dict)

    def merged(self, other: PendingPersist) -> PendingPersist:
        return PendingPersist(
            {**self.entries, **other.entries},
            self.failing + other.failing,
            self.inert + other.inert,
            self.outcomes + other.outcomes,
            {**self.outcome_fps, **other.outcome_fps},
            self.ids | other.ids,
            {**self.outcome_status, **other.outcome_status},
        )


class SessionBaseline:
    """The suite-global half of the baseline, computed ONCE per session.

    Three passes ran per FUNCTION and two of them provably cannot vary by function:

      * ``failing_on_baseline`` calls a bare ``test_fn()``; ``original_func`` only gates
        a ``__code__`` check. Its answer is a property of the SUITE.
      * ``_baseline_failures`` patches the original OVER ITSELF — a no-op — so it also
        just asks "does this test pass?".
      * ``trace_line_coverage`` traces the whole suite and then keeps one function's
        lines. The TRACE is global; only the intersection is per-function.

    So the cost was ``O(3 × suite × functions)`` before any mutant ran. Hoisted here it
    is ``O(3 × suite)`` once, plus a set-intersection per function. Measured on Prism
    (445 tests): 28.6s of baseline PER FUNCTION, 89% of wall clock, and enough to eat a
    10s per-file budget whole — that function then reported 0 mutants, i.e. the budget
    was spent entirely on recomputing a constant.

    ONLY VALID FOR ZERO-ARG CALLABLES, which is why this is opt-in and set exclusively
    by the live-session path. ``_baseline_failures`` is suite-global only because the
    patch is a no-op AND the call convention does not vary; under the LEGACY runner the
    unpatched path calls ``test_fn(original)``, whose convention depends on ``qualname``
    per function, so the answer is not a constant there. Live-session callables are
    keyword-only zero-arg wrappers, so both hold.

    ``truncated`` names the tests a ``trace_budget_s`` CUT mid-trace. Their coverage is
    under-counted by construction, so it must be reported rather than folded in silently: a
    budget-shortened trace is indistinguishable downstream from "no test reaches this line",
    which would turn a timing accident into a false completeness verdict.
    """

    __slots__ = (
        "arcs",
        "failing",
        "identity_conflicts",
        "identity_standing",
        "incomplete_reach",
        "inert",
        "inert_ids",
        "n_tests",
        "outcomes",
        "pending_persist",
        "proof_basis",
        "replayed",
        "traced",
        "truncated",
        "uncontained",
    )

    def __init__(
        self,
        traced: dict[str, dict[str, set[int]]],
        failing: list[str],
        inert: set[int],
        n_tests: int,
        truncated: set[str] | None = None,
        inert_ids: set[str] | None = None,
        uncontained: set[str] | None = None,
        arcs: dict[str, dict[str, set[tuple[int, int]]]] | None = None,
        replayed: set[str] | None = None,
        outcomes: dict[str, str] | None = None,
        incomplete_reach: dict[str, str] | None = None,
    ) -> None:
        self.traced = traced
        # Cells a `persist=False` build held back from the trace cache (see `PendingPersist`); None
        # when the build persisted itself or had nothing to write.
        self.pending_persist: PendingPersist | None = None
        self.failing = failing
        self.inert = inert
        self.n_tests = n_tests
        self.truncated = truncated or set()
        # Per-TestId branch edges, keyed exactly like `traced` (#17). Empty on an older baseline or
        # a build that did not request arcs; a consumer reads it as "no arc evidence", never as
        # "no branch reached". Spliced by `affected` in `replaced`, since it is test-id-keyed.
        self.arcs = arcs or {}
        # `inert` addressed by TEST ID rather than `id()` (issue #17). The `id()` form is a
        # fact about THIS heap and cannot key the traced map, which is why line completeness
        # was judged from a union that still contained baseline-failing tests: the engine knew
        # which CALLABLES were barred from kill attribution and had no way to say which TRACE
        # ENTRIES they owned. Both are kept — `inert` stays the attribution filter (exact, and
        # cheap on object identity), this is the evidence filter.
        self.inert_ids = inert_ids or set()
        # Tests whose traced worker hit the budget and could NOT be confirmed stopped (#19).
        # Strictly worse than `truncated`: that one is under-counted coverage, this one means a
        # runaway is still executing in this process, so every LATER measurement in the session
        # shares it. #14 made the mutation runner refuse to gate on that condition; the baseline
        # trace reached it through a path that discarded the answer.
        self.uncontained = uncontained or set()
        # Tests whose reach was REPLAYED from the trace cache, not measured this session (#20). Kept
        # apart from the freshly-traced ones so the proof view can refuse a replay (source-keyed reach
        # can go stale under a fixture/config change) while routing still uses it. Empty on a cold
        # cache or the pre-#20 path — nothing replayed means every trace is fresh and admissible.
        self.replayed = replayed or set()
        # Each test's TYPED baseline outcome (#17, `trace_evidence.baseline_outcome`), for EVERY test
        # this baseline ran on the original: `inert_ids` says "did not pass", this says how — and a
        # skipped or expected-failure test, which `inert_ids` cannot see, is not `passed` here. Its
        # KEYS are therefore the tests this baseline SCREENED, which is what `_build_test_scope`'s
        # whole-pool fallback admits (#31). None — never an empty dict — when the baseline was built
        # without recording outcomes (a hand construction): then it cannot name who was screened.
        self.outcomes: dict[str, str] | None = outcomes
        # Tests whose reach the tracer could not fully observe, with the code saying why (#17 —
        # `incomplete_thread`: a thread the test started outlived its traced run). Their missing
        # lines are UNKNOWN to the proof ledger, never "not reached". Absent = complete.
        self.incomplete_reach = incomplete_reach or {}
        # The live collection's OWN module-identity standing, conflicting names, and node-ID proof
        # basis (#58), captured ONCE under the session scope by `build_session_baseline`, where the
        # manifest is admissible. Defaulted here so a baseline built by any other path reads as
        # `unobserved` with an empty basis — never a false frozen basis. The per-mutant collect-only
        # discoveries overwrite `_LAST_MANIFEST`, so a read at result-assembly time finds scope 0;
        # storing it on the once-per-session baseline is the one place it stays admissible.
        self.identity_standing: str = "unobserved"
        self.identity_conflicts: tuple[str, ...] = ()
        self.proof_basis: tuple[tuple[str, str], ...] = ()

    def replaced(
        self,
        affected: set[str],
        removed_ids: set[int],
        partial: SessionBaseline,
        n_tests: int,
    ) -> SessionBaseline:
        """This baseline with every test named in ``affected`` re-measured from ``partial``.

        Writing ONE test file invalidated the whole baseline, so the next read re-traced the
        entire suite to learn what one file changed — and a consumer that writes tests in a loop
        (converge) paid that per pass. Measured on Detective's own 312-test suite: 4 full traces,
        8.6s, 60% of wall clock, to write 3 tests. Nothing about the other 311 tests changed, and
        re-measuring a constant is the same refusal-of-provably-irrelevant-work the engine already
        applies to mutants and `trace_suite` applies to the per-function trace.

        ``affected`` is keyed by test NAME because ``traced`` is, and that keying is why this
        takes a name set rather than a file: ``trace_suite`` UNIONS duplicate ``__name__``s
        across files, so a name the written file merely SHARES with another module cannot be
        dropped — its other owner's coverage would vanish with it, and a test whose coverage is
        absent is one `_build_test_scope` never runs, which reports a mutant it kills as a
        surviving behavioral gap. The caller therefore re-traces every CURRENT owner of an
        affected name and hands the result here; this method only splices.

        ``removed_ids`` are the ``id()``s of callables that left the suite. They must be dropped
        explicitly: ``inert`` is keyed by object identity, and an id whose object has been freed
        can be reused by a later allocation — a stale entry would bar an unrelated test from kill
        attribution. Every id kept here belongs to a callable the live suite still references, so
        none can dangle.
        """
        traced = {k: v for k, v in self.traced.items() if k not in affected}
        traced.update(partial.traced)
        # Arcs splice exactly like `traced` — same test-id keys, same affected set — so a rewritten
        # test's old branch edges drop with its old line trace and the re-measured ones take over.
        arcs = {k: v for k, v in self.arcs.items() if k not in affected}
        arcs.update(partial.arcs)
        return SessionBaseline(
            traced,
            [n for n in self.failing if n not in affected] + partial.failing,
            {i for i in self.inert if i not in removed_ids} | partial.inert,
            n_tests,
            {n for n in self.truncated if n not in affected} | partial.truncated,
            # Spliced by AFFECTED like the other id-keyed sets, not by `removed_ids`: this one
            # is addressed by test id, so a re-measured test's old verdict must drop with its
            # old trace entry or a rewritten test keeps the previous version's outcome.
            {n for n in self.inert_ids if n not in affected} | partial.inert_ids,
            # NOT spliced by `affected`: a runaway this session could not stop is a fact about
            # the PROCESS, not about the test that started it. Re-tracing that test cannot
            # retract it, and dropping the entry would let a rewritten file quietly restore
            # gateability to a session that is still hosting the thread.
            self.uncontained | partial.uncontained,
            arcs,
            # A re-traced test is FRESHLY measured, so it LEAVES `replayed` — spliced by `affected`
            # like the other id-keyed sets. `partial.replayed` is a fresh miss (empty), so this just
            # drops the re-measured names from the replay set, promoting them back to admissible (#20).
            {n for n in self.replayed if n not in affected} | partial.replayed,
            # Typed outcomes splice by `affected` too (#17): a rewritten test's old outcome drops
            # with its old trace. If EITHER side recorded none, the splice cannot name the screened
            # set exactly, so it says so (None) rather than under-report it (#31).
            (
                {
                    **{n: o for n, o in self.outcomes.items() if n not in affected},
                    **partial.outcomes,
                }
                if self.outcomes is not None and partial.outcomes is not None
                else None
            ),
            {
                **{n: c for n, c in self.incomplete_reach.items() if n not in affected},
                **partial.incomplete_reach,
            },
        )


class LazySessionBaseline:
    """A :class:`SessionBaseline` that is not built until something actually reads it.

    The hoist made the baseline suite-global; this makes it DEMAND-driven, and the two together
    are what let a cache save anything. Built eagerly, the baseline is the whole cost of a run —
    it traces the entire suite before the consumer's first line of work — and a consumer whose
    own cache answers the question then never touches it. Measured on Regenesis: a warm-cache
    `detective diagnose` still paid 191s to trace 240 tests, then served the profile from disk
    and dropped the trace unread. The cost sat OUTSIDE the region the cache protects, so the
    cache could not amortise the only thing worth amortising.

    Deferring costs nothing: a run that needs the baseline builds it on first read and every
    later function reuses it exactly as before, while a run answered from cache never builds it
    at all. The eager/lazy difference is invisible to a caller — same object, same values, same
    once-per-session guarantee.

    The build closure must carry its OWN stream guard. Eagerly, the caller could wrap the build;
    lazily it fires deep inside the consumer's call stack, where nothing is wrapping it, and the
    baseline RUNS the target's suite — arbitrary code that can leave `sys.stdout` replaced.
    Whatever wraps this must therefore live in the closure, not around the site that stores it.
    """

    __slots__ = (
        "_batched",
        "_budgets",
        "_build",
        "_built",
        "_pending",
        "_regime_digest",
        "_target_files",
        "_value",
        "build_seconds",
    )

    def __init__(
        self,
        build: Callable[..., SessionBaseline],
        budgets: tuple[float | None, float | None] | None = None,
        regime_digest: str = "",
        target_files: frozenset[str] = frozenset(),
    ) -> None:
        # Takes an optional subset of callables: the same closure builds the whole baseline
        # (subset=None) and the partial one `refresh` splices in, so both are measured under
        # identical target files and budgets by construction rather than by discipline.
        self._build = build
        self._value: SessionBaseline | None = None
        self._built = False
        # Wall seconds the FIRST build took (W#29). The baseline is a once-per-session cost, built
        # lazily by whichever function is profiled first, so that function's own budget used to pay
        # for the whole suite's trace (`_build_mutant`: 1035.9 s, 0/62 mutants, in the badge run).
        self.build_seconds = 0.0
        self._budgets = budgets
        # Cells held back by `expand(..., persist=False)`, written once by `flush()`.
        self._pending: list[PendingPersist] = []
        # Whether the build closure can hold persistence back at all (`persist=` / `carry=`). The
        # production closure (Wesker.ci) can; a test's bare closure or an older seam may not — then a
        # batched expand degrades to the per-step save rather than guessing at the closure's kwargs.
        # Probed ONCE by signature, never by catching a TypeError from a call that may have done work.
        try:
            import inspect as _inspect

            _params = _inspect.signature(build).parameters
            self._batched = "persist" in _params and "carry" in _params
        except (TypeError, ValueError):
            self._batched = False
        # The pytest execution-regime digest of THIS session's collection (#63), fixed when the
        # closure is stored — like the budgets above, readable without forcing the trace, so a cache
        # key can bind the regime a verdict was measured under before deciding to measure at all.
        self._regime_digest = regime_digest
        # The real paths of the files the build closure TRACES (Detective #103). The trace records only
        # these files' lines, so this baseline answers for a function in one of them and for nothing
        # else: read for a function in any other file it yields empty coverage, no test routes, and
        # no mutant dies, which every consumer read as a VALID empty measurement. Empty means the
        # constructor did not say (a test's bare closure), and a consumer must then not assume a set.
        self._target_files = frozenset(target_files)

    def get(self) -> SessionBaseline:
        """The baseline, building it on first call. Memoised — the pass runs at most once.

        `_built` and `_value` encode ONE state in two fields, and only their agreement made the
        return type honest — `_built is True` implies `_value is not None`, which nothing checks
        and which a future `reset()` or a partial-refresh splice could break without touching
        this method. The invariant is now asserted where it is relied on, so a violation names
        the broken memo instead of returning `None` to a caller annotated `SessionBaseline`.
        """
        if not self._built:
            began = time.monotonic()
            self._value = self._build()
            self._built = True
            self.build_seconds = time.monotonic() - began
        if self._value is None:
            raise RuntimeError(
                "LazySessionBaseline memo is inconsistent: built but empty. "
                "The build closure must return a SessionBaseline, never None."
            )
        return self._value

    @property
    def built(self) -> bool:
        """Whether the pass has actually run — for callers that must not force it."""
        return self._built

    @property
    def budgets(self) -> tuple[float | None, float | None] | None:
        """The ``(per_test, session)`` trace budgets this baseline is built with, or None.

        Readable WITHOUT forcing the build: the budgets are fixed when the closure is stored, not
        when it runs, so a consumer can ask what a verdict WOULD be measured under before deciding
        whether it needs the measurement at all. That ordering is the whole point — the one caller
        that needs this reads it to build a cache key, and a key that forced the trace it is trying
        to avoid would defeat the laziness above.
        """
        return self._budgets

    @property
    def regime_digest(self) -> str:
        """The pytest execution-regime digest of this session's collection, or ``""`` (#63).

        Readable WITHOUT forcing the build, for the same reason and the same caller as ``budgets``:
        the regime is fixed by the session's collection (which already happened when this holder was
        stored), so a cache key can bind it before deciding whether it needs to measure at all. Empty
        outside a live session or when no manifest was captured — the caller must then leave its key
        unchanged, never invent a regime.
        """
        return self._regime_digest

    @property
    def target_files(self) -> frozenset[str]:
        """The real paths of the files this baseline's trace covers, or empty when not declared.

        Readable WITHOUT forcing the build, like ``budgets``. It is the seam's own contract made
        checkable: ``run_with_live_suite`` traces the session baseline "once for all of" its target
        files, and for any other file "the per-function baseline stands". A consumer about to profile a
        function in a file NOT listed here must measure it on that per-function baseline, because this
        one holds no line of that file (Detective #103).
        """
        return self._target_files

    def invalidate(self) -> None:
        """Discard the built baseline so the next read rebuilds it from the CURRENT suite.

        The baseline is a measurement OF a suite: which test covers which line, which tests fail
        on the unmutated original. Add a test to the suite and every one of those answers is out
        of date — the new test is simply absent from `traced`, so `_build_test_scope` finds no
        covering tests for it and the mutation loop never runs it. It is not "a bit stale": the
        test cannot kill anything, so a consumer that WRITES tests scores the suite it had before
        it wrote them, and reports its own work as unspecified behaviour (measured: 18 kills on
        disk, 2 reported).

        Cheap precisely because the baseline is lazy: this drops the value, and the next reader
        pays for a rebuild only if there IS a next reader. A run that writes tests and stops
        never re-traces at all.
        """
        self._value = None
        self._built = False

    def refresh(
        self,
        affected: set[str],
        removed_ids: set[int],
        retrace: list[Callable[..., None]],
        n_tests: int,
    ) -> bool:
        """Re-measure only the tests ``affected`` names, keeping the rest. True if spliced.

        `invalidate` is correct but total: it answers "one file changed" by re-measuring every
        file. The other tests' coverage is a CONSTANT across a write that did not touch them —
        so the next read paid the whole suite to rediscover what it already knew. Measured on
        Detective's own suite: converge did 4 full 312-test traces (8.6s, 60% of wall clock) to
        write 3 tests; only the written file's tests were ever new.

        Nothing is built if nothing was built: the lazy build already reads the CURRENT live
        suite, so a not-yet-forced baseline is not stale, and forcing a trace here to service a
        write is precisely the eager cost `LazySessionBaseline` exists to defer.

        DEGRADES TO `invalidate`, never to a wrong answer. A partial build runs the consumer's
        own test code, so it can fail in ways this module cannot enumerate; a half-spliced
        baseline would under-report coverage, and an under-covered test is one the mutation loop
        never runs — a false survivor, the exact lie the live session exists to prevent. So any
        failure drops the whole value and the next reader re-traces, which is what today does
        unconditionally: the fast path can only ever be skipped, never be wrong.
        """
        if not self._built or self._value is None:
            return False
        try:
            partial = self._build(retrace)
            self._value = self._value.replaced(affected, removed_ids, partial, n_tests)
        # BLE001: see DEGRADES above; correctness over speed
        except Exception:  # noqa: BLE001
            self.invalidate()
            return False
        return True

    def freshen_proof(self, covering: list[Callable[..., None]]) -> bool:
        """Re-observe the PROOF-facing tests FRESH this session, so their reach leaves `replayed`.

        The persistent trace cache serves a test's line reach by source key, and a replayed reach is
        inadmissible for proof (#20): it was not observed under THIS session's fixtures / conftest /
        config, so a warm run's certificate rested on an empty admissible ledger and reported a false
        gap. `refresh` cannot fix it — its partial `_build` consults the same cache and simply replays
        the rows. This re-traces exactly `covering` with the cache BYPASSED (`fresh=True`), so
        `partial.replayed` is empty and `replaced` promotes those tests back to admissible. The cache
        stays a shortlist; execution this session is the certificate. SELECTIVE by design — only this
        function's covering tests are re-measured, never the suite — and it DEGRADES to a no-op on any
        failure, exactly like `refresh`: a half-spliced basis would under-report coverage, which is the
        false survivor the live session exists to prevent.
        """
        from Wesker.ci import callable_test_id

        if not self._built or self._value is None or not covering:
            return False
        # Only a test whose reach was REPLAYED needs re-observing; a freshly-traced one is already
        # admissible and re-tracing it is a wasted double-trace on a cold run. Nothing replayed in the
        # covering set means nothing to promote — a true no-op.
        replayed = self._value.replayed
        covering = [t for t in covering if callable_test_id(t) in replayed]
        if not covering:
            return False
        try:
            affected = {callable_test_id(t) for t in covering}
            # Drop the affected callables' id-keyed `inert` entries too: a cache-FAILING test that
            # PASSES fresh this session must leave `inert`, not only `inert_ids`, or a rebuilt scope
            # keeps excluding a freshly-green test. Same objects (re-traced, not re-collected) so ids
            # match; `partial.inert` re-adds only the ones that still fail.
            removed = {id(t) for t in covering}
            partial = self._build(covering, fresh=True)
            spliced = self._value.replaced(
                affected, removed, partial, self._value.n_tests
            )
            # Collection IDENTITY (#58) is about WHICH tests were collected; freshening RE-TRACES
            # existing items, it does not re-collect, so self's basis is authoritative. Set it HERE,
            # not in shared `replaced`: its other caller (`refresh` after a write) DID re-collect and
            # must not inherit a stale-confirmed basis.
            spliced.identity_standing = self._value.identity_standing
            spliced.identity_conflicts = self._value.identity_conflicts
            spliced.proof_basis = self._value.proof_basis
            self._value = spliced
        # BLE001: see `refresh`: correctness over speed
        except Exception:  # noqa: BLE001
            self.invalidate()
            return False
        return True

    def seed(self, candidates: list[Callable[..., None]]) -> None:
        """Build the baseline over ONLY the routed candidate subset, not the whole suite (#15,
        target-first). The first forced read measures ``candidates`` instead of ``get()``'s full
        collection, so a function whose teaching basis is a handful of tests never traces the other
        hundreds. A no-op once built (seeded or full), so the once-per-session guarantee holds; the
        DRIVER widens a seeded basis with :meth:`expand` when a mutant survives the seed.
        """
        if self._built:
            return
        # A prior trace may decide ORDER, never proof. In particular, a cached negative can become
        # positive after fixture/module context changes; measuring the small candidate basis fresh
        # makes stale reach structurally incapable of producing a false survivor (#15/#20).
        self._value = self._build(candidates, fresh=True)
        self._built = True

    def expand(self, more: list[Callable[..., None]], persist: bool = True) -> bool:
        """Widen a seeded baseline by measuring ``more`` and splicing them in — lazy widening.

        Nothing is dropped (``affected`` is empty): the existing seeded coverage stays and the new
        tests are added, so a mutant that survived the seed can be re-evaluated against the widened
        basis. Returns False (a no-op) when there is nothing built to widen or nothing to add.

        DEGRADES to :meth:`invalidate`, never to a wrong answer — exactly like :meth:`refresh`. A
        partial build runs the consumer's test code and can fail; a half-spliced basis would
        under-report coverage, and an under-covered test is one the mutation loop never runs — a
        false survivor. So the widening can be skipped (the next read re-traces in full) but can
        never be half-applied.

        ``persist=False`` holds this step's trace-cache write back (`PendingPersist`) for one
        :meth:`flush` at the widen's end — the per-step save was a full rewrite of the whole cache
        per single-test batch, O(n²) over a widen. Honoured only when the build closure takes the
        batching parameters (``_batched``); otherwise the step persists itself as before, so a cell
        is never lost to an older seam.
        """
        if not self._built or self._value is None or not more:
            return False
        try:
            # fresh=True bypasses the trace cache: a widened test's reach must be observed THIS
            # session, never replayed. A stale cached "covers no target line" would drop the test
            # from `_tests_for`, hiding a real kill as a false survivor (#Fix-B/#20) — the one thing
            # the widen exists to prevent. The seed's own reach is freshened separately by
            # `freshen_proof`; the widened tests have no such pass, so they must be fresh here.
            if persist or not self._batched:
                partial = self._build(more, fresh=True)
            else:
                partial = self._build(more, fresh=True, persist=False)
                held = getattr(partial, "pending_persist", None)
                if held is not None:
                    self._pending.append(held)
            self._value = self._value.replaced(
                set(), set(), partial, self._value.n_tests + partial.n_tests
            )
        # BLE001: see `refresh`: correctness over speed
        except Exception:  # noqa: BLE001
            self.invalidate()
            return False
        return True

    def flush(self) -> bool:
        """Write every cell :meth:`expand` held back, in ONE save. True if something was written.

        Runs a persisting build over NO tests with the merged held-back data as ``carry``: the build
        loads the cache, merges the carried cells and outcomes as if it had measured them, and saves
        once (its checkpoint is skipped — nothing was traced). Best-effort like `trace_cache.save`
        itself: a failure drops the pending cells (they were routing evidence for a LATER run, never
        this run's proof basis) and returns False. A no-op when nothing is pending or the closure
        cannot batch.
        """
        if not self._pending or not self._batched:
            self._pending = []
            return False
        merged = self._pending[0]
        for held in self._pending[1:]:
            merged = merged.merged(held)
        self._pending = []
        try:
            self._build([], fresh=True, persist=True, carry=merged)
        # BLE001: persistence is best-effort; the measurement already stands
        except Exception:  # noqa: BLE001
            return False
        return True

    def fork(self) -> LazySessionBaseline:
        """A fresh, UNBUILT holder over the same build closure, budgets, and regime — for a
        per-function seeded baseline that must not contaminate the session's shared holder (Fix B #1).

        The session baseline is shared across every function profiled in a session; seeding it with
        ONE function's candidates leaves a truthy trace map whose entries intersect a SIBLING's lines
        to empty sets, so ``_tests_for`` selects nothing and the sibling reports false survivors
        (reproduced: a baseline seeded for `alpha` killed 0/3 of `beta`'s mutants). A target-first
        driver therefore forks its OWN holder, seeds its candidates, and installs it for the duration
        of that one function's profiling — the shared holder and every other function's are untouched.
        Session identity is read from :func:`session_identity`, not from the baseline, so a fork
        carries no per-function identity to lose.
        """
        return LazySessionBaseline(
            self._build,
            budgets=self._budgets,
            regime_digest=self._regime_digest,
            target_files=self._target_files,
        )


# Set only by the live-session path; None everywhere else, so every existing caller
# (Detective included) keeps the exact per-function behaviour it has today.
_SESSION_BASELINE: ContextVar[LazySessionBaseline | None] = ContextVar(
    "wesker_session_baseline", default=None
)


def baseline_build_seconds() -> float:
    """Seconds the live session's baseline took to build, or 0.0 before it is built or outside a session (W#29).

    Read before and after a function's first scope is built: the difference is a once-per-session
    cost that function did not incur on its own account, and its per-function budget must not be
    charged for it.
    """
    holder = _SESSION_BASELINE.get()
    return holder.build_seconds if isinstance(holder, LazySessionBaseline) else 0.0


def session_baseline() -> SessionBaseline | None:
    """The live session's baseline, built on demand, or None outside a live session.

    The single read point. Both consumers go through here so neither can forget to resolve the
    holder, and so "is there a session?" stays separable from "build it".
    """
    holder = _SESSION_BASELINE.get()
    return holder.get() if holder is not None else None


# Session-level module identity (#5/#58), captured ONCE at session setup where the collection manifest
# is admissible. It lives HERE, not on any function's baseline: a per-function fork or a widen splice
# mutates the baseline, and identity is a SESSION fact (about the collection), so an exact kill matrix
# must never ship with a discarded certificate basis (`identity=unobserved, proof_basis=()`).
_SESSION_IDENTITY: ContextVar[
    tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]] | None
] = ContextVar("wesker_session_identity", default=None)


def session_identity() -> (
    tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]] | None
):
    """The live collection's ``(standing, conflicts, proof_basis)`` for THIS session, or None outside
    one. Read from the session ContextVar, never from a (mutable) baseline — see ``_SESSION_IDENTITY``.
    A standalone profile has no session identity here and does its own ``_live_collection_identity``.
    """
    return _SESSION_IDENTITY.get()


def _freshen_proof_covering(
    test_functions: list[Callable[..., None]],
    line_cov: dict[str, list[int]],
    exec_lines: list[int],
    scope_tests: bool,
) -> bool:
    """Re-observe THIS function's covering tests FRESH before the mutation loop, so a reach the
    trace cache replayed leaves the admissible ledger — the certificate then stops reporting a false
    gap on a warm run (#20). The persistent cache keeps its ROUTING value (``line_cov`` here was
    built through it), but PROOF rests on execution this session. Selective: only tests whose reach
    touches this function's executable lines are re-measured, never the suite. Called from BOTH
    profiling entry points, next to the shared ``_build_test_scope``, so the two cannot drift.

    Returns True iff the baseline was spliced — the caller MUST then re-derive its whole scope
    (`_tests_for`, `line_cov`, arcs, `failing`) from the freshened basis with FRESH containers, or it
    keeps consuming the pre-freshen local coverage and relabels those STALE cached lines admissible
    (the very thing this exists to stop). No-op (False) without a live session, without scoping, or
    when nothing covering was replayed.
    """
    holder = _SESSION_BASELINE.get()
    if holder is None or not scope_tests or not exec_lines:
        return False
    from Wesker.ci import callable_test_id

    exec_set = set(exec_lines)
    covering_ids = {
        tid for tid, lines in line_cov.items() if exec_set.intersection(lines)
    }
    if not covering_ids:
        return False
    covering = [t for t in test_functions if callable_test_id(t) in covering_ids]
    return bool(covering) and holder.freshen_proof(covering)


def session_budgets() -> tuple[float | None, float | None] | None:
    """The ``(per_test, session)`` trace budgets the live session's baseline is built under, or
    None outside a live session. Does NOT force the build.

    The read point for "what actually produced this verdict". Inside a live session the baseline —
    and therefore ``truncated`` and every absent ``line_coverage`` — comes from THESE budgets;
    the per-function ``trace_budget_s`` arguments are not consulted at all (see
    ``_build_test_scope``'s precedence). A consumer that caches a verdict must key it on these,
    or it keys on numbers that had no bearing on the answer and serves one budget's measurement
    to another's question.
    """
    holder = _SESSION_BASELINE.get()
    return holder.budgets if holder is not None else None


def session_regime_digest() -> str:
    """The pytest execution-regime digest the live session's baseline is built under, or ``""``
    outside a live session (#63). Does NOT force the build — mirrors :func:`session_budgets`.

    The read point for "which pytest regime produced this verdict". A consumer that caches a verdict
    must key it on this, or a warm verdict measured under one regime (plugin set / import mode /
    rootdir / ini) is served to a run under another. Empty means no live session or no captured
    manifest — the caller leaves its key unchanged rather than invent a regime.
    """
    holder = _SESSION_BASELINE.get()
    return holder.regime_digest if holder is not None else ""


def build_session_baseline(
    test_functions: list[Callable[..., None]],
    target_files: set[str],
    timeout_ms: float = 5000,
    trace_budget_s: float | None = DEFAULT_TRACE_BUDGET_S,
    trace_progress: Callable[[int, int, float], None] | None = None,
    trace_session_budget_s: float | None = DEFAULT_TRACE_SESSION_BUDGET_S,
    project_root: str | None = None,
    fresh: bool = False,
    regime_digest: str = "",
    within_run: dict | None = None,
    persist: bool = True,
    carry: PendingPersist | None = None,
) -> SessionBaseline:
    """Run the suite-global baseline passes ONCE. See :class:`SessionBaseline`.

    ``persist=False`` measures exactly as before but writes NOTHING to the persistent cache: the
    build's fresh cells and outcomes ride out on the result as ``pending_persist`` (see
    :class:`PendingPersist`) for the caller to merge and write once — the item-incremental widen's
    per-step save was a full rewrite of the whole cache per single-test batch. ``carry`` is that
    merged held-back data handed to a later persisting build (typically over NO tests), which writes
    it alongside its own; the flush therefore costs one save, not one per step.

    ``project_root`` turns on the PERSISTENT cache (`Wesker.trace_cache`) and is the difference
    between once-per-session and once-per-suite-state. Both passes here measure constants, and a
    ContextVar forgets them at process exit, so a CLI — one target per invocation — re-measured
    the whole suite for every function. `None` keeps the pre-cache behaviour exactly.

    ``inert`` is computed by running each test AS-IS (no patch): with the original code
    in place that is precisely "does this test fail regardless of any mutation?", which
    is what bars it from kill attribution.

    ``trace_budget_s`` caps EACH test's traced pass; the names it cuts land on
    ``SessionBaseline.truncated`` for the caller to report. The run passes below already have
    ``timeout_ms``; the TRACE pass had no bound at all, and it is the slower of the two by far
    (a callback per line). Because this baseline is computed once and reused by every function,
    one heavy test stalls the whole session before a single mutant runs — the failure mode is a
    silent hang, not a slow answer. ``None`` = unbounded = the historical behavior.
    """
    from Wesker import trace_cache  # local: trace_cache imports nothing from engine
    from Wesker.ci import _PROJECT_ROOT, callable_item_status, callable_test_id

    # Publish the session root BEFORE anything is keyed. Every id minted from here on —
    # the traced map below, and the kill vocabulary inside `evaluate_mutant` several frames
    # away — reads it, so the two agree by construction rather than by threading (issue #16).
    if project_root is not None:
        _PROJECT_ROOT.set(project_root)

    # Both passes below measure a CONSTANT: the trace is function-independent (see `trace_suite`),
    # and so is "does this test pass on the unmutated original". They were re-run per invocation
    # because the result lived in a ContextVar. Persisted, the first target in a repo pays and
    # every later one does not. Off (project_root=None) it behaves exactly as before.
    budgets = (trace_budget_s, trace_session_budget_s)
    targets_fp = trace_cache.targets_fingerprint(target_files) if project_root else ""
    persisted_cache = (
        trace_cache.load(project_root, targets_fp, budgets, regime_digest)
        if project_root
        else None
    )
    # A proof-facing partial bypasses every cache READ, but still writes its fresh observation back
    # below. That is how one function's widen becomes routing evidence for a sibling in the same
    # file without ever becoming the sibling's proof basis (#15/#20).
    cache = {} if (fresh and project_root) else persisted_cache

    truncated: set[str] = set()
    uncontained: set[str] = set()
    # Reach served from the cache, not measured this session (#20) — routing-usable, proof-inadmissible.
    replayed: set[str] = set()
    # Branch edges alongside statements (#17), populated from the v4 cache cell on a hit and from a
    # fresh trace on a miss — so a warm session carries arcs without re-tracing for them.
    arcs: dict[str, dict[str, set[tuple[int, int]]]] = {}
    # Tests whose reach the tracer could not fully observe (#17): a thread they started outlived
    # their traced run. Their missing lines are unknown, never "not reached".
    incomplete_reach: dict[str, str] = {}

    # The traced tests' output is not the run's (W#52). The trace runs each test in a worker the trace's
    # own join waits for, so the quarantine is held HERE, by the joining thread, and released around the
    # progress report that follows each test: what the tests print is discarded, what the run says is not.
    quarantine = contextlib.ExitStack()
    quarantine.enter_context(quarantined_output())

    def _claim_after_each(done: int, total: int, elapsed_ms: float) -> None:
        nonlocal quarantine
        quarantine.close()
        try:
            # `trace_suite` reports a test once its trace is over, and runs one test at a time: a worker
            # a bounded join left running since the last report is THAT test's (W#29). The trace's own
            # join cannot name it, so the name is attached here, where the loop is known.
            if 0 < done <= len(test_functions):
                claim_abandoned(callable_test_id(test_functions[done - 1]))
            if trace_progress is not None:
                trace_progress(done, total, elapsed_ms)
        finally:
            quarantine = contextlib.ExitStack()
            quarantine.enter_context(quarantined_output())

    try:
        traced = _trace_suite(
            test_functions,
            target_files,
            trace_budget_s,
            truncated,
            _claim_after_each,
            trace_session_budget_s,
            cache,
            uncontained,
            arcs,
            replayed,
            within_run=within_run,
            incomplete_reach=incomplete_reach,
        )
    finally:
        quarantine.close()
    failing: list[str] = []
    inert: set[int] = set()
    # `inert` is keyed by id() — a fact about THIS heap — so it can never be read from disk.
    # The NAMES are what persist; the ids are rebuilt here against the live callables. Same
    # information, addressed by something that survives a process boundary.
    prior_failing, prior_inert, prior_outcomes, prior_outcome_fps = (
        trace_cache.load_outcomes(project_root, targets_fp, budgets, regime_digest)
        if (project_root and persisted_cache)
        else ([], [], [], {})
    )
    # The TYPED outcomes the prior runs measured (#17). `failing`/`inert` alone read a skipped or
    # expected-failure test as passed, so an outcome is reused only when its type was persisted too.
    prior_status = (
        trace_cache.load_outcome_status(
            project_root, targets_fp, budgets, regime_digest
        )
        if (project_root and persisted_cache)
        else {}
    )
    entries_out = dict(persisted_cache or {})
    entries_out.update(cache or {})
    if carry is not None:
        # A batched widen's held-back cells (`PendingPersist`), written as if THIS build measured
        # them — it is the persisting build the flush hands them to.
        entries_out.update(carry.entries)
    # The checkpoint protects a trace that was just PAID FOR: skipped when persistence is held back
    # (the flush writes once) and when nothing was traced (a flush build over no tests).
    if persist and project_root and cache is not None and test_functions:
        # CHECKPOINT REACH BEFORE the second (plain outcome) pass. An interruption there must not
        # erase the exact trace just paid for. Outcome qualification is separately keyed per TestId
        # below, so a checkpointed item with no outcome is re-run, never assumed green (#15/#17).
        trace_cache.save(
            project_root,
            targets_fp,
            budgets,
            entries_out,
            prior_failing,
            prior_inert,
            regime_digest,
            prior_outcomes,
            prior_outcome_fps,
            prior_status,
        )

    prior_failing_set = set(prior_failing)
    prior_inert_set = set(prior_inert)
    prior_outcome_set = set(prior_outcomes)
    current_ids = {callable_test_id(t) for t in test_functions}
    current_inert: list[str] = []
    current_outcomes: set[str] = set()
    current_outcome_fps: dict[str, str] = {}
    # Every test this build ran (or exactly re-used) on the original, TYPED (#17). Its keys are the
    # tests this baseline SCREENED — the only ones `_tests_for`'s fallback may run (#31).
    current_status: dict[str, str] = {}
    for test_fn in test_functions:
        test_id = callable_test_id(test_fn)
        test_fp = trace_cache.test_fingerprint(test_fn)
        # A proof-facing fresh partial re-observes outcome as well as reach. A normal warm build may
        # reuse an exact per-TestId outcome; absence means unmeasured, not green — and so does an
        # outcome persisted without its type (#17), which would otherwise read a skip as a pass.
        if (
            not fresh
            and test_id in prior_outcome_set
            and prior_outcome_fps.get(test_id) == test_fp
            and test_id in prior_status
        ):
            outcome = (
                "assertion"
                if test_id in prior_failing_set
                else ("inert" if test_id in prior_inert_set else None)
            )
            typed = prior_status[test_id]
        else:
            outcome = _run_test_with_timeout(
                test_fn, None, True, _stretched_wall_ms(timeout_ms)
            )
            # A worker this run could not stop is still alive in this process, and the trace pass
            # above is not the only place one is made: this pass used to file it as an ordinary
            # failing test and say nothing (W#29, the #14 class).
            if baseline_probe_disposition(outcome) == "uncontained":
                uncontained.add(test_id)
            # Read the live item's own category right after the run it describes (#17): the runner
            # returns normally for a skip and an expected failure, so `outcome` alone reads both
            # as a pass.
            typed = baseline_outcome(outcome, callable_item_status(test_fn))
        current_status[test_id] = typed
        current_outcomes.add(test_id)
        current_outcome_fps[test_id] = test_fp
        if outcome is not None:
            inert.add(id(test_fn))
            current_inert.append(test_id)
            if baseline_failure_standing(outcome, typed) == "wrong_expectation":
                # An assertion that fails on correct code is a WRONG EXPECTATION — the
                # narrower thing failing_on_baseline reports to a human. Other outcomes
                # are ambiguous and are barred from attribution without accusation, and so
                # is an assertion pytest did not count as the test's own verdict (a fixture's
                # setup, a teardown — typed `error`), which the run code alone cannot tell (#17).
                failing.append(test_id)
    pending: PendingPersist | None = None
    if project_root and cache is not None and not persist:
        # HELD BACK (a batched widen step): nothing touches the disk; this build's own fresh cells
        # and outcomes ride out on the result for `LazySessionBaseline.flush` to write once.
        pending = PendingPersist(
            dict(cache),
            tuple(failing),
            tuple(current_inert),
            tuple(sorted(current_outcomes)),
            dict(current_outcome_fps),
            frozenset(current_ids),
            dict(current_status),
        )
    elif project_root and cache is not None:
        # Persist the individually COMPLETE cells even when a sibling was cut. `trace_suite` never
        # inserts a cut cell, so that TestId remains absent/UNKNOWN on the next run; discarding the
        # other N-1 exact observations because one item timed out defeats per-TestId routing and is
        # unnecessary. What is forbidden is persisting the CUT item, not the safe remainder (#15).
        # Replace the current subset's outcome cells and preserve every other TestId. This is the
        # outcome analogue of the trace splice above; exact identities make partial persistence
        # deterministic rather than all-or-nothing. A `carry` (held-back cells from batched widen
        # steps) is merged as part of the current subset: its TestIds are replaced, not duplicated.
        carried_ids: frozenset[str] = carry.ids if carry is not None else frozenset()
        replaced_ids = current_ids | carried_ids
        carried_failing = list(carry.failing) if carry is not None else []
        carried_inert = list(carry.inert) if carry is not None else []
        carried_outcomes = set(carry.outcomes) if carry is not None else set()
        failing_out = (
            [tid for tid in prior_failing if tid not in replaced_ids]
            + carried_failing
            + failing
        )
        inert_out = (
            [tid for tid in prior_inert if tid not in replaced_ids]
            + carried_inert
            + current_inert
        )
        outcomes_out = sorted(
            (prior_outcome_set - replaced_ids) | carried_outcomes | current_outcomes
        )
        outcome_fps_out = {
            tid: fp for tid, fp in prior_outcome_fps.items() if tid not in replaced_ids
        }
        if carry is not None:
            outcome_fps_out.update(carry.outcome_fps)
        outcome_fps_out.update(current_outcome_fps)
        status_out = {
            tid: st for tid, st in prior_status.items() if tid not in replaced_ids
        }
        if carry is not None:
            status_out.update(carry.outcome_status)
        status_out.update(current_status)
        trace_cache.save(
            project_root,
            targets_fp,
            budgets,
            entries_out,
            failing_out,
            inert_out,
            regime_digest,
            outcomes_out,
            outcome_fps_out,
            status_out,
        )
    # Capture the live collection's OWN identity + node-ID proof basis HERE (#58), inside the
    # session scope where the manifest is admissible — the per-mutant collect-only discoveries run
    # later and would leave `_LAST_MANIFEST` at scope 0 for a result-assembly read. The passes above
    # call the test callables directly (no pytest collection), so the scoped manifest is still current.
    _standing, _conflicts, _basis = _live_collection_identity()
    _sb = SessionBaseline(
        traced,
        failing,
        inert,
        len(test_functions),
        truncated,
        set(current_inert),
        uncontained,
        arcs,
        replayed,
        current_status,
        incomplete_reach,
    )
    _sb.identity_standing = _standing
    _sb.identity_conflicts = _conflicts
    _sb.proof_basis = _basis
    _sb.pending_persist = pending
    return _sb


def baseline_probe_disposition(outcome: str | None) -> str:
    """What a baseline probe's outcome MEANS for the measurement (#14, pure — pinned).

    ``_run_test_with_timeout`` answers two different questions through one ``str | None``
    channel, and that conflation is the whole defect this splits. Four of its values name a
    KILL REASON — the test did not pass, so it cannot distinguish a mutant from the original
    and is inert for attribution. ``"uncontained"`` is not a kill reason at all: it says the
    worker is STILL RUNNING, may still be mutating shared state, and therefore that no
    measurement taken afterwards can be trusted. Its docstring listed only the four, so every
    caller written against the documented contract read ``is not None`` as "some kill reason"
    and filed a live worker as merely inert. That is exactly what happened at three call
    sites, and why #14's fix reached the mutant loop — the only caller it rewrote — and
    nowhere else.

    Returns a NAMED state rather than a bool because the three are not two. "passed", "did
    not pass", and "we could not tell, and the process is now untrustworthy" have genuinely
    different consequences: the first is usable evidence, the second is dropped from
    attribution, the third must invalidate the whole run. Collapsing any pair reintroduces
    the bug — folding uncontained into inert silently discards a containment failure, and
    folding it into usable credits a kill to a test that may not have finished.

    Total over the channel: an outcome this does not recognise is INERT, not usable. A new
    kill reason added later is by construction "did not pass", so the conservative default is
    the correct one; only ``None`` — an actual clean pass — earns ``usable``.

    A FOURTH state since #28, and it is the one the default would get wrong: ``nested_measurement``
    — the test runs the engine, and the held baseline guard refused its nested measurement before
    it could wait for itself. Not a pass, so not usable. Not "did not pass" either: the test was
    never observed to fail, and filing it inert bars it from attribution, so every mutant only it
    covers would be evaluated against no test at all and scored a plain survivor — a claim about
    the suite manufactured from a limit of this regime. Its own name lets the caller keep the test
    and leave the mutant loop to name each outcome it cannot measure.
    """
    if outcome is None:
        return "usable"
    if outcome == "uncontained":
        return "uncontained"
    if outcome == "nested_measurement":
        return "nested_measurement"
    return "inert"


def baseline_failure_standing(run_code: str | None, outcome: str) -> str:
    """Whether a test's baseline run is a WRONG EXPECTATION a person should read (#17, pure — pinned).

    ``failing_tests`` names the narrower thing a human can act on: an assertion that fails on the
    UNMUTATED program. Both baselines decided it from the run code alone — ``"assertion"`` — one line
    after computing the TYPED outcome (`trace_evidence.baseline_outcome`) from the same run. The run
    code cannot see which pytest PHASE raised: a fixture whose setup asserts is an AssertionError too,
    so pytest's ERROR was filed as a failed expectation and Detective's audit told the reader "is the
    TEST's expectation wrong, or is the CODE broken?" about a test that never reached its own
    assertions (measured 2026-10-25: typed ``error``, named in ``failing_tests``).

      "wrong_expectation"    the run raised AssertionError AND pytest says the test ``failed``: its
                             own assertion does not hold on the original. The only code that names.
      "not_an_expectation"   it raised AssertionError, but the typed outcome says it never ran to a
                             verdict of its own (``error``: setup or teardown) or pytest does not count
                             it (``skipped`` / ``xfailed``, or a category this does not know). Barred
                             from attribution like any inert test, accused of nothing.
      "not_failing"          no AssertionError at all. Other run codes stay barred without accusation,
                             as before: under the direct-call contract a crash is ambiguous.
    """
    if run_code != "assertion":
        return "not_failing"
    if outcome == "failed":
        return "wrong_expectation"
    return "not_an_expectation"


def _baseline_failures(
    test_functions: list[Callable[..., None]],
    original_func: Callable[..., Any] | None,
    qualname: str | None,
    timeout_ms: float = 5000,
    outcomes: dict[str, str] | None = None,
    assertions: list[str] | None = None,
) -> tuple[set[int], set[str]]:
    """``id()`` of every test that FAILS against the UNMUTATED function, under
    ``evaluate_mutant``'s own call convention, AND the NAMED reasons the baseline was compromised.

    The second element is not decoration. This runs the suite BEFORE any mutant exists, so an
    uncontained worker here poisons every measurement that follows — and the old ``set[int]``
    return had nowhere to say so, which is precisely why it said nothing and the caller
    reported a gateable profile over zero usable tests (#14).

    NAMES, not a bool (2026-09-10). It carried a bare flag that the caller turned into the single
    literal ``"baseline_probe"``. A second way to be compromised then had two bad options: borrow
    that name and assert something false, or stay silent. Silent was measured and it was worse
    than the hang it replaced — a run whose execution lock was unavailable reported
    ``Incomplete: 5 killable · 0/14 killed``, i.e. "your suite is weak" for a run that measured
    NOTHING. Distinct causes need distinct names; the set is consumed by emptiness, so adding one
    reaches the containment verdict without any consumer needing to know it.

    Such a test fails no matter what the mutation does, so crediting it with a kill
    measures the harness, not the suite. It cannot distinguish correct code from a
    mutant and must be barred from attribution entirely.

    Keyed by identity, not name: parametrized cases share a ``__name__``, and only
    some of them may be runnable.

    Two questions consume this one bounded execution: ``assertions`` collects only an
    ``AssertionError`` (a wrong expectation), while the inert set asks whether the test can
    distinguish anything at all. A crash, timeout or refused nested measurement must never
    accuse the test of a wrong expectation. Re-running the assertion question with a bare
    ``test_fn()`` used to recursively re-enter profiling outside the containment boundary.

    Measured on prism/economics.py::analyze (131 mutants): TestAnalyze.test_basic_output
    was credited with 123 crash "kills" while calling ``analyze`` exactly ZERO times —
    it is a bound method needing ``(tmp_path, monkeypatch)`` fixtures, so it raised
    TypeError before reaching the function under test, identically on the original.

    ``outcomes`` (optional) receives each probed test's TYPED baseline outcome by test id (#17,
    ``trace_evidence.baseline_outcome``) — the same probe, read finer: "did not pass" is the
    attribution question, while the proof ledger needs to know a skip from a failure. A test that
    could not be probed at all is ``error``. Untouched when the probe does not run (no genuine
    original): no test was screened, and none is recorded as if it were.
    """
    if original_func is None or not qualname:
        return set(), set()
    func_name = qualname.split(".")[-1]
    # A baseline is only meaningful against the GENUINE original. Several callers
    # deliberately STUB original_func (e.g. ``lambda *_a: None``) when they only want
    # the mutation loop; running the suite against a stub makes every real test "fail
    # on baseline", drops the entire suite, and reports the resulting survivors as an
    # honest result. Identity check, matching the convention the tracer already uses:
    # the callable must actually be the function we are mutating.
    probe = _unwrap_descriptor(original_func)
    if getattr(probe, "__name__", None) != func_name:
        return set(), set()
    from Wesker.ci import callable_item_status, callable_test_id

    inert: set[int] = set()
    compromised: set[str] = set()
    for test_fn in test_functions:
        # THE GUARD BELONGS HERE TOO, and this is the site the proof requirement found. This
        # function patches the same namespaces through the same helpers as `evaluate_mutant`,
        # but it is NOT `evaluate_mutant`, so serializing that one left this one racing — the
        # sibling-path miss. Held across patch → run → restore, because a restore visible to
        # another thread is exactly the mid-test body change that was measured.
        # BOUNDED here, and only here. A thread parked in this acquire is the case `interrupt`'s
        # BOUNDARY names: blocked outside the interpreter, so an `abandon` injection cannot land
        # until the acquire returns on its own -- at which point the thread HOLDS the lock and
        # dies owning it, orphaning it for the rest of the process. Giving up first is what stops
        # that from being created, and `_NESTED_GUARD_S` is short because losing that race IS the
        # mechanism -- not because a shorter wall is cheaper.
        try:
            with _execution_guard(timeout_s=_NESTED_GUARD_S) as _proof:
                patched, saved, patch_target = _patch_mutant_into_test(
                    _proof, test_fn, qualname, original_func
                )
                try:
                    run_code = _run_test_with_timeout(
                        test_fn, probe, patched, _stretched_wall_ms(timeout_ms)
                    )
                    typed = baseline_outcome(run_code, callable_item_status(test_fn))
                    # A wrong expectation by the TYPED outcome, not the run code alone (#17).
                    if (
                        assertions is not None
                        and baseline_failure_standing(run_code, typed)
                        == "wrong_expectation"
                    ):
                        assertions.append(callable_test_id(test_fn))
                    if outcomes is not None:
                        outcomes[callable_test_id(test_fn)] = typed
                    disposition = baseline_probe_disposition(run_code)
                    # An uncontained probe is BOTH: inert, because a test that never finished
                    # cannot be credited with distinguishing anything; and a containment failure,
                    # because the worker is still live. Recording only the first is the bug — it
                    # is what let a live thread read as an ordinary unrunnable test.
                    if disposition == "uncontained":
                        compromised.add("baseline_probe")
                    # A refused NESTED measurement (#28) is kept: the test runs the engine, so under
                    # this held guard its outcome on the original is unobservable, not red. Barring
                    # it would make every mutant only it covers a plain survivor; kept, the mutant
                    # loop refuses it again and names that mutant `nested_measurement` — unscored,
                    # never a kill and never a survivor. A failure under a mutant BEFORE its nested
                    # point remains attributable: the original passed that prefix to reach it.
                    if disposition not in ("usable", "nested_measurement"):
                        inert.add(id(test_fn))
                # BLE001: an unrunnable baseline is itself inert
                except Exception:  # noqa: BLE001
                    inert.add(id(test_fn))
                    if outcomes is not None:
                        outcomes[callable_test_id(test_fn)] = "error"
                finally:
                    _unpatch_mutant(_proof, patched, saved, patch_target, func_name)
        except ExecutionLockUnavailable:
            # BOTH, and under its OWN name. Inert, because a test that cannot run cannot detect.
            # And compromised, because an execution lock that could not be taken poisons every
            # measurement after it exactly as an uncontained worker does — MEASURED: reporting
            # only the first turned a hang into `0/14 killed`, which reads as a weak suite for a
            # run that measured nothing. Not "baseline_probe": that names a worker still live
            # after its timeout, which this is not, and two causes with different remedies must
            # not share a signifier.
            inert.add(id(test_fn))
            compromised.add("execution_lock_unavailable")
            if outcomes is not None:
                outcomes[callable_test_id(test_fn)] = "error"
    return inert, compromised


def attribution_standing(inert: bool, screened: bool) -> str:
    """Whether ONE pool test may be credited with a kill (#31, pure — pinned).

    ``_tests_for``'s whole-pool fallback ran every test not KNOWN to fail on the original — and "not
    known to fail" collapsed two different facts into one truthy check: "the baseline ran it and it
    passed" and "the baseline never ran it". Since Detective ``071fc73`` the pool is the CONSULTED
    set, and a widen-admitted test sits in it before the widen traces it, so it reached the fallback
    unscreened. Measured: a test asserting ``scale(3) == 7`` against a function returning 6 was
    credited with killing both def-line mutants of the ``factor=2`` default — by assertion, on a
    result reporting itself gateable — because the baseline had never asked whether it passes.

    * ``barred``     — the baseline ran it and it does not pass on the original (Filter 1): it fails
      whatever the mutant does, so it can distinguish nothing. Checked first — a known failure is the
      most definite thing known about a test.
    * ``unscreened`` — the baseline never ran it this session, so it MAY fail on the original. It may
      not run against a mutant until it is screened; where a mutant needed it (a whole-pool fallback),
      it is that mutant's typed-unknown remainder, reported by name — never silently "no test".
    * ``usable``     — screened and passing on the original: its failure under a mutant is a kill.
    """
    if inert:
        return "barred"
    if not screened:
        return "unscreened"
    return "usable"


def mutant_scope_route(
    scope_tests: bool,
    has_line_data: bool,
    mutated_line: int | None,
    line_in_body: bool,
) -> str:
    """Which tests may run against ONE mutant, and if not the covering ones, WHY (#31, pure — pinned).

    Test-impact scoping runs a mutant against the tests that EXECUTE its line. Where the engine
    cannot say which those are, it falls back to the whole pool of USABLE tests
    (:func:`attribution_standing`) — the conservative direction, since missing coverage must not
    manufacture a survivor. The fallback's cause is named rather than folded, because each has a
    different remedy and the report carries it beside a survivor's typed-unknown remainder:

    * ``unscoped``        — the caller turned scoping off (the A/B path): the pool, by request.
    * ``no_line_data``    — no traced coverage at all for this function.
    * ``no_mutated_line`` — the mutator could not report where it fired.
    * ``off_body_line``   — the line is outside the traced body: a default, an annotation or a
      decorator on the ``def`` line (#30) — "no data", never "no test".
    * ``covering``        — the tests whose trace executed the mutated line.
    """
    if not scope_tests:
        return "unscoped"
    if not has_line_data:
        return "no_line_data"
    if mutated_line is None:
        return "no_mutated_line"
    if not line_in_body:
        return "off_body_line"
    return "covering"


def _build_test_scope(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    test_functions: list[Callable[..., None]],
    original_func: Callable[..., Any] | None,
    scope_tests: bool,
    precomputed_line_data: tuple[dict[str, list[int]], list[str]] | None = None,
    qualname: str | None = None,
    trace_budget_s: float | None = None,
    truncated: set[str] | None = None,
    trace_progress: Callable[[int, int, float], None] | None = None,
    trace_session_budget_s: float | None = None,
    uncontained: set[str] | None = None,
    arcs_out: dict[str, list[tuple[int, int]]] | None = None,
    outcomes_out: dict[str, str] | None = None,
    reach_out: dict[str, str] | None = None,
    unscreened_out: dict[str, dict[str, Any]] | None = None,
) -> tuple[
    Callable[[Mutant], list[Callable[..., None]]],
    dict[str, list[int]],
    list[int],
    list[str],
]:
    """Build the mutant -> covering-tests resolver shared by both profiling entry points.

    Two independent filters, in order:

    1. ATTRIBUTION. A test that fails against the UNMUTATED original fails regardless
       of any mutation, so it cannot distinguish a mutant from correct code. Such a
       test is dropped from the kill loop entirely (see ``_baseline_failures``). This
       is the honesty guard: without it, one unrunnable test manufactures a 100% kill
       rate. It applies to the scoped AND unscoped paths — they share this resolver,
       so a defect here cannot hide on one side. And it needs the baseline to have RUN
       the test (#31, :func:`attribution_standing`): a test in the pool the session
       baseline never screened — a widen-admitted test before the widen traces it — may
       fail on the original too, so it runs against NO mutant until it is screened.

    2. SCOPING. A test can only kill a mutant if it EXECUTES the mutated line, so
       evaluating each mutant against just the tests covering that line yields
       identical verdicts at a fraction of the cost. Verdict-EXACTNESS rests on:

         * an empty covering set is only meaningful for a line the coverage data COULD
           have described. A line outside the traced denominator means "no data", not
           "no test", and must fall back to the full set.
         * the trace follows the threads a test starts while it runs (#17). What a thread
           that outlives the test executes afterwards is not observed — but it also cannot
           change that test's verdict, which was fixed when the test returned, so for
           KILLS the observed window is the whole story; that incompleteness qualifies only
           the proof ledger's absences (``TraceEvidence.reach``).

    Filter 1 is what makes filter 2 sound without a compensation hack. A fails-on-
    baseline test used to be force-joined to EVERY scoped set, so that scoped matched
    unscoped — the two agreed, but on an inflated number. Barring it from attribution
    makes both honest, and the two still agree.

    Baseline data comes from three places, in precedence order: an explicit
    ``precomputed_line_data``; a live-session :class:`SessionBaseline` (computed once
    for the whole suite — see that class for why the per-function passes were redundant);
    or, failing both, the per-function passes themselves.

    Returns ``(_tests_for, line_cov, exec_lines, failing)`` so callers can also report
    the line-coverage axis. Lives here, used by both ``run_function_profiling`` and
    ``run_function_converged``, so the two can never drift apart on soundness.

    ``outcomes_out`` receives each screened test's TYPED baseline outcome and ``reach_out`` the
    tests whose reach was incompletely observed (#17), from whichever of the three sources
    decided this scope — so the ledger a caller builds reads the same baseline the scope did.

    ``unscreened_out`` (#31) is kept current by the RESOLVER: each time it routes a mutant to the
    whole-pool fallback (:func:`mutant_scope_route`) while unscreened pool tests exist, it records
    ``{mutant_id: {"scope": route, "unscreened_tests": [...]}}`` — the tests that mutant's verdict
    was NOT measured against, by name — and drops the entry once a later scope has screened them
    or the mutant routes to its covering tests. A survivor carries it into its record, so "no test
    killed this" never silently stands for "these consulted tests were never run".
    """
    exec_lines = sorted(_executable_lines(func_node))
    # Resolving the holder is what BUILDS the baseline (see `LazySessionBaseline`). Reaching
    # here means a real profiling pass is under way and the coverage is about to be used, which
    # is exactly the demand the laziness waits for.
    session = session_baseline()
    inert: set[int] = set()
    # Typed outcomes of the screened tests, and the tests whose reach was not fully observed (#17).
    _typed: dict[str, str] = {}
    _reach: dict[str, str] = {}
    # The tests the baseline SCREENED (#31), when only some of the pool were: the session baseline,
    # which a target-first driver seeds with its candidates and widens later. None everywhere else —
    # the per-function probe runs over this very pool (or, with no genuine original, there is no
    # baseline at all), so no pool test is screened while another is not.
    _screened: set[str] | None = None
    if precomputed_line_data is not None:
        # An adaptive-probe caller already ran this baseline over the same tests+function;
        # reuse it so a probe + follow-up run don't trace twice. Deterministic, so the
        # reused map is identical to what a fresh trace would produce here.
        line_cov, failing = precomputed_line_data
        inert, _unc = _baseline_failures(
            test_functions, original_func, qualname, outcomes=_typed
        )
        if _unc and uncontained is not None:
            # Union the NAMES it reported rather than re-asserting one. The probe used to hand
            # back a bool and this site turned it into a single literal, so a second way to be
            # compromised had to lie or stay silent; it stayed silent, and a hang became a
            # confident `0/14 killed`. The set is read by emptiness downstream, so a new name
            # reaches the containment verdict without any consumer knowing it exists.
            uncontained.update(_unc)
    elif session is not None:
        # Suite-global baseline, already paid for once. Only the per-function
        # intersection is left, and it is a set operation over data in hand.
        target_file = _definition_file(original_func)
        line_cov = _coverage_from_trace(
            session.traced, target_file or "", set(exec_lines)
        )
        # Arcs come from the SAME session baseline, filtered to this function's lines (#17). Only
        # the session path carries them — a precomputed-probe or per-function trace has no arc
        # map — so a consumer that asked for arcs but hit those paths reads an empty ledger, not
        # a false "no branch reached".
        if arcs_out is not None:
            arcs_out.update(
                _arcs_from_trace(session.arcs, target_file or "", set(exec_lines))
            )
        failing = session.failing
        inert = session.inert
        _typed = dict(session.outcomes or {})
        _reach = dict(session.incomplete_reach)
        _screened = set(session.outcomes) if session.outcomes is not None else None
        if truncated is not None:
            truncated |= (
                session.truncated
            )  # the suite-level cut is this function's cut too
        # The suite-level containment failure is this function's too, for the same reason. It
        # was computed once for the whole session and read by ONE of the two profiling paths
        # (#19 wired it into the exhaustive one only), so routing it through the shared scope
        # builder is what stops the two drifting apart again.
        if session.uncontained and uncontained is not None:
            # NAMED, and only while the worker lives (W#29). This used to add the marker
            # "session_baseline", which names no test, for every function of the session, and kept
            # it for the life of the process: one test in the baseline's trace made 572 functions
            # partial. The names are on the baseline already. A worker that has since ended shares
            # nothing with a measurement that begins now; one that has not is named, with the
            # place it is parked, in every function it can still touch.
            uncontained.update(
                name
                for name in sorted(session.uncontained)
                if abandoned_standing(name) != "ended"
            )
    elif original_func is not None:
        line_cov = _trace_line_coverage(
            test_functions,
            original_func,
            set(exec_lines),
            trace_budget_s,
            truncated,
            trace_progress,
            trace_session_budget_s,
            incomplete_reach=_reach,
        )
        failing = []
        inert, _unc = _baseline_failures(
            test_functions, original_func, qualname, outcomes=_typed, assertions=failing
        )
        if _unc and uncontained is not None:
            # Union the NAMES it reported rather than re-asserting one. The probe used to hand
            # back a bool and this site turned it into a single literal, so a second way to be
            # compromised had to lie or stay silent; it stayed silent, and a hang became a
            # confident `0/14 killed`. The set is read by emptiness downstream, so a new name
            # reaches the containment verdict without any consumer knowing it exists.
            uncontained.update(_unc)
    else:
        line_cov, failing = {}, []
    if outcomes_out is not None:
        outcomes_out.update(_typed)
    if reach_out is not None:
        reach_out.update(_reach)

    from Wesker.ci import (
        callable_test_id,
    )  # local: `ci` imports this module at module scope

    # Filter 1 — bar tests that cannot distinguish anything from the kill loop, and hold back the
    # ones the baseline never ran (#31). `usable` is exactly "screened and passing on the original":
    # it used to be "not KNOWN to fail", which let an unscreened test that fails on the original
    # through the whole-pool fallback below, credited with every mutant it "killed".
    _tid = {id(t): callable_test_id(t) for t in test_functions}
    _standing = {
        id(t): attribution_standing(
            id(t) in inert, _screened is None or _tid[id(t)] in _screened
        )
        for t in test_functions
    }
    usable = [t for t in test_functions if _standing[id(t)] == "usable"]
    unscreened_ids = [
        _tid[id(t)] for t in test_functions if _standing[id(t)] == "unscreened"
    ]

    # Keyed by TEST ID, because `line_cov` is (issue #16) — `trace_suite` and
    # `trace_line_coverage` both key on `ci.callable_test_id`, and this table is what those
    # keys are looked up IN. Keyed by `__name__` against TestId keys every lookup misses,
    # `covering_by_line` comes back empty, and every mutant is evaluated against no tests at
    # all: a silent 0-killed verdict under `scope_tests=True` that still agrees with itself.
    # `test_scoped_and_unscoped_verdicts_agree` is the guard that catches exactly this.
    #
    # The list value is retained though a TestId now identifies ONE item: a backend that
    # yields the same id twice must not lose an owner, and the cost is a one-element list.
    tests_by_name: dict[str, list[Callable[..., None]]] = {}
    for _tf in usable:
        tests_by_name.setdefault(_tid[id(_tf)], []).append(_tf)
    covering_by_line: dict[int, list[Callable[..., None]]] = {}
    if scope_tests and line_cov:
        for tname, lines in line_cov.items():
            fns = tests_by_name.get(tname, [])
            for ln in lines:
                covering_by_line.setdefault(ln, []).extend(fns)

    # HERMETIC-FIRST ordering for the kill loop (perf, VERDICT-INDEPENDENT). `evaluate_mutant`
    # short-circuits on the first assertion/exception kill, so a fast HERMETIC test that kills a
    # mutant should run BEFORE a shape-hazardous one (subprocess / thread / signal — typically SLOW,
    # e.g. a 50s live-game system test), sparing that slow test on every mutant a cheap test already
    # kills; only genuine survivors — and lines ONLY the slow test covers — then pay it. The kill
    # VERDICT is order-independent (any assertion kill wins regardless of order, see `evaluate_mutant`),
    # so this reorders and never changes `killed`/`killed_by`. A STABLE sort keeps discovery order
    # within each group. Hermeticity is computed ONCE over `usable` (the resilient check re-derives
    # shape from source on the live path, where the `__wesker_shape__` stamp is absent) and reused.
    from Wesker.isolation import callable_is_hermetic

    _herm = {id(t): callable_is_hermetic(t) for t in usable}

    def _hermetic_first(fns: list[Callable[..., None]]) -> list[Callable[..., None]]:
        return sorted(fns, key=lambda t: not _herm.get(id(t), True))

    usable = _hermetic_first(usable)
    covering_by_line = {
        ln: _hermetic_first(fns) for ln, fns in covering_by_line.items()
    }

    exec_line_set = set(exec_lines)

    def _tests_for(mutant: Mutant) -> list[Callable[..., None]]:
        route = mutant_scope_route(
            scope_tests,
            bool(line_cov),
            mutant.mutated_line,
            mutant.mutated_line in exec_line_set,
        )
        if route == "covering":
            if unscreened_out is not None:
                unscreened_out.pop(mutant.mutant_id, None)
            return covering_by_line.get(mutant.mutated_line, [])
        # Cannot scope this mutant: every SCREENED usable test runs (#31). What the pool holds that
        # the baseline never screened is this mutant's typed-unknown remainder, recorded by name.
        if unscreened_out is not None:
            if unscreened_ids:
                unscreened_out[mutant.mutant_id] = {
                    "scope": route,
                    "unscreened_tests": list(unscreened_ids),
                }
            else:
                unscreened_out.pop(mutant.mutant_id, None)
        return usable

    return _tests_for, line_cov, exec_lines, failing


def _carry_unscreened(
    survivor_records: list[dict], unscreened: dict[str, dict[str, Any]]
) -> None:
    """Stamp each survivor with its mutant's CURRENT typed-unknown remainder, or clear a stale one (#31).

    ``unscreened`` is the map ``_build_test_scope``'s resolver keeps current
    (``{mutant_id: {"scope": route, "unscreened_tests": [...]}}``). Applied once the widen is over, so
    a survivor names exactly the consulted tests its verdict was never measured against — and one the
    widen went on to screen carries nothing. Both profiling paths call it, so they cannot report the
    remainder differently.
    """
    for record in survivor_records:
        entry = unscreened.get(record.get("mutant_id", ""))
        if entry:
            record.update(entry)
        else:
            record.pop("scope", None)
            record.pop("unscreened_tests", None)


def dimension_budget(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    category: MutationCategory,
    docstring_positions: set[tuple[int, int]] | None = None,
) -> int:
    """The DOF-derived per-category budget: this function's degrees of freedom.

    A category's cover sets are SINGLETONS — each target site pins exactly one
    behavioral dimension (``VALUE:int``, ``ARITHMETIC:Add``, …), recorded by the
    category's own mutator in record mode. Under singleton covers the greedy
    round-robin of :func:`_greedy_dimension_order` covers ``min(m, D)`` of ``D``
    dimensions after ``m`` picks, so ``m = D`` covers every dimension EXACTLY —
    greedy is optimal here, not merely within ``(1−1/e)``.

    ``D`` is therefore the budget at which one pass reaches full DOF coverage,
    and any larger budget buys no additional dimension. It is the natural budget
    the theory names; a hardcoded constant is either short of it (partial DOF) or
    past it (redundant mutants within an already-covered dimension).

    STATE and EXCEPTION are generated as independent sub-modes with separate target
    indices, each selected against its own budget, so their DOF is the sum over
    sub-modes. A category listed here MUST match its generator's sub-mode list, or the
    budget disagrees with what is generated: too low silently truncates the category's
    coverage, too high spends budget on mutants that do not exist.
    Static: AST walk only, no compilation, no execution.
    """
    if category is MutationCategory.STATE:
        return sum(
            _live_dimension_count(_record_state_dimensions(func_node, mode))
            for mode, _desc in _STATE_SUB_MODES
        )
    if category is MutationCategory.EXCEPTION:
        return sum(
            _live_dimension_count(_record_exception_dimensions(func_node, mode))
            for mode, _desc in _EXCEPTION_SUB_MODES
        )
    if category is MutationCategory.DATAFLOW:
        return sum(
            _live_dimension_count(_record_dataflow_dimensions(func_node, mode))
            for mode, _desc in _DATAFLOW_SUB_MODES
        )
    return _live_dimension_count(
        _record_dimensions(func_node, category, docstring_positions)
    )


def dof_universe(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    categories: set[MutationCategory],
) -> int:
    """Total degrees of freedom of a function — the DOF-coverage denominator.

    The behavioral-dimension analogue of :func:`estimate_universe_size`: that
    counts mutation *targets*, this counts the distinct *dimensions* those targets
    pin. Reported alongside the mutant universe so a run states what fraction of
    the DOF space it covered.
    """
    return sum(dimension_budget(func_node, cat) for cat in categories)


def _greedy_dimension_order(keys: list[str]) -> list[int]:
    """Greedy submodular order over target indices by their dimension keys.

    Round-robins across distinct (live) dimensions in first-appearance order:
    round 0 takes one index per dimension (each a marginal-coverage-1 pick),
    round 1 a second per dimension, and so on. Prefixes therefore maximize the
    number of distinct behavioral dimensions covered — the greedy max-coverage
    schedule whose gap contracts by (1−1/k) per pick. Dead sites (no mutant)
    sink to the end. Deterministic; no seed.
    """
    groups: dict[str, list[int]] = {}
    key_order: list[str] = []
    for i, k in enumerate(keys):
        if k not in groups:
            groups[k] = []
            key_order.append(k)
        groups[k].append(i)

    live = [k for k in key_order if not _is_dead(k)]
    dead = [k for k in key_order if _is_dead(k)]

    result: list[int] = []
    depth = 0
    while True:
        progressed = False
        for k in live:
            g = groups[k]
            if depth < len(g):
                result.append(g[depth])
                progressed = True
        if not progressed:
            break
        depth += 1
    for k in dead:
        result.extend(groups[k])
    return result


def _select_greedy(
    keys: list[str],
    target_count: int,
    limit: int,
    pass_index: int,
) -> list[int]:
    """Select ``limit`` target indices for pass ``pass_index`` by greedy coverage.

    Pass p takes the window [p·limit, (p+1)·limit) of the greedy order, so the
    union across passes is a growing prefix of the (1−1/e)-optimal schedule.
    Falls back to the top window once the order is exhausted (converged).
    """
    order = [i for i in _greedy_dimension_order(keys) if i < target_count]
    seen = set(order)
    order += [i for i in range(target_count) if i not in seen]  # defensive: full cover
    lo = pass_index * limit
    window = order[lo : lo + limit]
    return window if window else order[:limit]


def generate_mutants(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    categories: set[MutationCategory],
    max_per_category: int | None = 0,
    seed: int | None = None,
    category_order: list[MutationCategory] | None = None,
    greedy: bool = True,
    pass_index: int = 0,
    observed_return_types: frozenset[str] | None = None,
) -> list[Mutant]:
    """Generate mutants for a function across specified categories.

    Args:
        func_node: The function AST node to mutate.
        max_per_category: Max mutants per category. ``None`` (DOF mode) derives
              the budget per category from the function itself —
              :func:`dimension_budget`, the count of distinct behavioral
              dimensions — so one pass covers every dimension exactly once and
              no budget is spent re-covering one. ``0`` = unlimited (exhaustive);
              a positive int pins an explicit budget.
        seed: Legacy deterministic shuffle seed. Only consulted when
              ``greedy=False`` (see below); retained for backward compatibility
              and the exhaustive/random-sampling fallback. ``None`` preserves
              AST-walk order.
        category_order: Optional priority ordering of categories. When provided,
              mutants are generated in this order (high-priority first). Categories
              in this list but not in ``categories`` are skipped. When None, uses
              alphabetical order.
        greedy: When True (default) and ``max_per_category > 0``, targets are
              selected by greedy behavioral-dimension coverage (Layer 2), which
              reaches ≥(1−1/e) of the optimally-coverable dimensions per budget
              (greedy_coverage_bound.lean) rather than sampling randomly.
        pass_index: Convergence pass. Pass p takes window
              [p·max_per_category, (p+1)·max_per_category) of the greedy order,
              so the union across passes grows the (1−1/e)-optimal prefix.
    """
    mutants: list[Mutant] = []
    ds_pos = _docstring_positions(func_node)

    if category_order is not None:
        order = [c for c in category_order if c in categories]
        # Append any categories not in the ordering (shouldn't happen, but defensive)
        for c in sorted(categories, key=lambda c: c.value):
            if c not in order:
                order.append(c)
    else:
        order = sorted(categories, key=lambda c: c.value)

    for cat in order:
        # STATE needs special handling: two independent sub-modes with
        # separate target counts so indices align with the transformer.
        if cat == MutationCategory.STATE:
            mutants.extend(
                _generate_state_mutants(
                    func_node, max_per_category, greedy=greedy, pass_index=pass_index
                )
            )
            continue
        # EXCEPTION, like STATE, carries independent sub-modes with separate target
        # index spaces, so it cannot go through the single-transformer path below.
        if cat == MutationCategory.EXCEPTION:
            mutants.extend(
                _generate_exception_mutants(
                    func_node, max_per_category, greedy=greedy, pass_index=pass_index
                )
            )
            continue
        # DATAFLOW: same independent-sub-mode shape (return_sub / name_sub).
        if cat == MutationCategory.DATAFLOW:
            mutants.extend(
                _generate_dataflow_mutants(
                    func_node, max_per_category, greedy=greedy, pass_index=pass_index
                )
            )
            continue
        # OUTPUT (μ⁻ Form A): independent sub-modes over return sites; each perturbation is
        # an ordinary Mutant with a rewritten return, so it rejoins the shared pipeline.
        if cat == MutationCategory.OUTPUT:
            mutants.extend(
                _generate_output_perturbations(
                    func_node,
                    max_per_category,
                    greedy=greedy,
                    pass_index=pass_index,
                    observed=observed_return_types,
                )
            )
            # Form B: the yields of a generator; the stale return and the raise of anything else.
            mutants.extend(_generate_output_wrappers(func_node))
            continue

        target_count = _count_targets(func_node, cat)
        # DOF mode (max_per_category is None): the budget IS this category's
        # degrees of freedom, so one pass covers every dimension exactly once.
        keys = _record_dimensions(func_node, cat, ds_pos) if greedy else []
        budget = (
            _live_dimension_count(keys)
            if max_per_category is None
            else max_per_category
        )
        limit = min(target_count, budget) if budget > 0 else target_count

        if budget > 0 and target_count > limit:
            if greedy:
                # Layer 2: greedy submodular selection by behavioral dimension.
                selected = _select_greedy(keys, target_count, limit, pass_index)
            elif seed is not None:
                # Legacy fallback: deterministic pseudo-random shuffle.
                indices = _stable_target_order(
                    list(range(target_count)), seed=seed, category=cat.value
                )
                selected = indices[:limit]
            else:
                selected = list(range(limit))
        else:
            # Exhaustive for this category (budget ≥ targets): order is irrelevant.
            selected = list(range(limit))

        for i in selected:
            mutated_tree = copy.deepcopy(func_node)
            transformer, desc = _make_transformer(cat, i, ds_pos)
            mutated_node = transformer.visit(mutated_tree)
            ast.fix_missing_locations(mutated_node)

            if transformer.applied:
                mid = _content_mutant_id(cat, mutated_node)
                mutants.append(
                    Mutant(
                        category=cat,
                        original_node=func_node,
                        mutated_node=mutated_node,
                        description=f"{mid}: {desc}",
                        location=getattr(func_node, "lineno", 0),
                        mutant_id=mid,
                        target_index=i,
                        mutated_line=transformer.mutated_lineno,
                        dimension=keys[i] if i < len(keys) else "",
                    )
                )

    return mutants


def _stable_target_order(indices: list[int], *, seed: int, category: str) -> list[int]:
    """Return a deterministic pseudo-shuffled order for target indices."""
    return sorted(indices, key=lambda idx: _stable_target_key(seed, category, idx))


def _stable_target_key(seed: int, category: str, idx: int) -> bytes:
    """Build a stable hash key for deterministic mutant sampling order."""
    payload = f"{seed}:{category}:{idx}".encode()
    return hashlib.sha256(payload).digest()


def _make_transformer(
    category: MutationCategory,
    index: int,
    docstring_positions: set[tuple[int, int]] | None = None,
) -> tuple[_BaseMutator, str]:
    """Create the appropriate transformer for a category + target index."""
    if category == MutationCategory.VALUE:
        return _ValueMutator(
            index, docstring_positions
        ), "replace constant with boundary value"
    if category == MutationCategory.BOUNDARY:
        return _BoundaryMutator(index), "off-by-one comparison"
    if category == MutationCategory.SWAP:
        return _SwapMutator(index), "transpose call arguments"
    if category == MutationCategory.STATE:
        return _StateMutator(index, "remove_assign"), "remove state assignment"
    if category == MutationCategory.TYPE:
        return _TypeMutator(index), "replace isinstance with True"
    if category == MutationCategory.ARITHMETIC:
        return _ArithmeticMutator(index), "replace arithmetic operator"
    if category == MutationCategory.LOGICAL:
        return _LogicalMutator(index), "replace logical operator"
    if category == MutationCategory.STMT:
        return _StmtMutator(index), "delete statement"
    if category == MutationCategory.EXCEPTION:
        # Reached only by a caller doing single-transformer generation; the normal path
        # routes EXCEPTION through _generate_exception_mutants (independent sub-modes).
        return _ExceptionMutator(index, "raise_type"), "replace raised exception type"
    if category == MutationCategory.DATAFLOW:
        # Same caveat: the normal path routes DATAFLOW through
        # _generate_dataflow_mutants (independent sub-modes).
        return _DataflowMutator(index, "return_sub"), "substitute returned reference"
    msg = f"Unknown category: {category}"
    raise ValueError(msg)


@dataclass
class BoundaryInput:
    """A synthesized boundary test input from a Compare mutation."""

    parameter: str
    boundary_value: int | float
    inputs: list[tuple[str, int | float]]  # [(param, value), ...]


def extract_boundary_inputs(mutant: Mutant) -> list[BoundaryInput]:
    """Extract boundary test inputs from a BOUNDARY mutant.

    Walks the original Compare node to find the parameter name and constant
    involved, then synthesizes inputs at boundary, boundary-1, boundary+1.
    Only works for Compare nodes comparing a Name to a numeric Constant.
    """
    if mutant.category != MutationCategory.BOUNDARY:
        return []

    results: list[BoundaryInput] = []
    orig_compares = [
        n for n in ast.walk(mutant.original_node) if isinstance(n, ast.Compare)
    ]
    mut_compares = [
        n for n in ast.walk(mutant.mutated_node) if isinstance(n, ast.Compare)
    ]

    for orig_cmp, mut_cmp in zip(orig_compares, mut_compares, strict=False):
        # Find the op that changed
        for orig_op, mut_op in zip(orig_cmp.ops, mut_cmp.ops, strict=False):
            if type(orig_op) is type(mut_op):
                continue
            # Found the mutated comparison — extract param + constant
            param, const = _extract_compare_parts(orig_cmp)
            if param and const is not None and isinstance(const, (int, float)):
                offsets = [0, -1, 1]
                inputs = [(param, const + off) for off in offsets]
                results.append(
                    BoundaryInput(
                        parameter=param,
                        boundary_value=const,
                        inputs=inputs,
                    )
                )
    return results


def _extract_compare_parts(
    cmp_node: ast.Compare,
) -> tuple[str | None, int | float | None]:
    """Extract (parameter_name, constant_value) from a Compare node.

    Handles both ``x < 10`` and ``10 < x`` orientations.
    """
    left = cmp_node.left
    comparators = cmp_node.comparators

    if isinstance(left, ast.Name) and len(comparators) == 1:
        comp = comparators[0]
        if isinstance(comp, ast.Constant) and isinstance(comp.value, (int, float)):
            return left.id, comp.value
    if (
        isinstance(left, ast.Constant)
        and isinstance(left.value, (int, float))
        and len(comparators) == 1
        and isinstance(comparators[0], ast.Name)
    ):
        return comparators[0].id, left.value
    return None, None


# ── Mutant Evaluation ─────────────────────────────────────────────


def _is_private_copy(module_name: str, private_prefix: str) -> bool:
    """True for a module belonging to the private self-profiling copy of this package.

    THE ONE THING THIS EXISTS FOR. When Wesker profiles Wesker, the engine driving the run is
    imported a second time under ``private_prefix`` (see ``Wesker.self_profile``) so that the
    public ``Wesker.*`` modules can be mutated freely without the engine eating its own mutant
    mid-flight. Both copies are compiled from the SAME source files, so they carry the SAME
    ``co_filename`` — which means ``_co_filename_matches`` cannot tell them apart, and the
    patch loop would install the mutant into the private copy too, reintroducing exactly the
    self-mutation this design removes.

    The module NAME is the only thing that differs between the two copies, so it is the only
    thing that can discriminate them. Matching on the name rather than on the filename is
    therefore not a stylistic choice; it is the whole mechanism.

    Takes the NAME rather than the module so it stays a total function of two strings: the
    caller does the ``getattr``. A predicate that took the module object could only be
    exercised with a live module, which is not expressible as a test input — and a guard whose
    correctness cannot be pinned is not a guard worth having.

    Costs nothing when no private copy exists: no module is named ``_wesker_self`` in an
    ordinary run, so this is a failed prefix check per module and the patch behaviour for every
    other project is bit-for-bit unchanged.
    """
    return module_name.startswith(private_prefix)


def _safe_code(obj: Any) -> Any:
    """``obj.__code__`` or None, surviving a foreign module's hostile ``__getattr__``.

    ``_patch_module_qualified`` scans every module in ``sys.modules`` and asks each
    attribute for its ``__code__`` to match the function under test by co_filename. Some
    libraries return a PROXY for ANY attribute name rather than raising AttributeError —
    ``torch._classes`` is the canonical case — so ``getattr(mod, func_name, None)`` yields a
    proxy (the ``None`` default never fires), and asking that proxy for ``__code__`` raises a
    RuntimeError (``Tried to instantiate class '<name>.__code__'``). That exception used to
    escape the scan, escape ``evaluate_mutant``, and route EVERY mutant to un-evaluable
    survivor: a whole torch-importing module read as ``0/N killed``, silently — the one
    outcome measurement must never produce (a false all-survived is a false clean bill).
    Any exception here just means "not the function we are looking for" — skip it.
    """
    try:
        return getattr(obj, "__code__", None)
    # BLE001: a library proxy raises anything for `__code__` (see above)
    except Exception:  # noqa: BLE001
        return None


def _precompute_patch_targets(
    func_name: str | None,
    source_path: str | None,
    qualname: str | None = None,
) -> list[tuple[Any, bool]]:
    """Discover the current module-qualified patch targets for one evaluation (#40).

    Scans sys.modules to identify modules or owner classes binding the original function,
    returning [(target, is_method)]. Owners are rediscovered under the execution lock:
    reloads and re-exports can replace bindings without changing container lengths.
    """
    if not func_name or not source_path:
        return []
    import sys

    from Wesker.self_profile import PRIVATE_PREFIX

    targets: list[tuple[Any, bool]] = []
    seen: set[int] = set()
    for mod in list(sys.modules.values()):
        if mod is None or _is_private_copy(
            getattr(mod, "__name__", ""), PRIVATE_PREFIX
        ):
            continue
        try:
            obj = getattr(mod, func_name, None)
        except Exception:  # noqa: BLE001, S112
            continue
        code = _safe_code(obj)
        if code is None:
            continue
        try:
            if (
                _co_filename_matches(code.co_filename, source_path)
                and id(mod) not in seen
            ):
                targets.append((mod, False))
                seen.add(id(mod))
        except Exception:  # noqa: BLE001, S112
            continue

    if qualname and "." in qualname:
        owner_parts = qualname.split(".")[:-1]
        method = qualname.split(".")[-1]
        for mod in list(sys.modules.values()):
            if mod is None or _is_private_copy(
                getattr(mod, "__name__", ""), PRIVATE_PREFIX
            ):
                continue
            owner: Any = mod
            try:
                for part in owner_parts:
                    owner = getattr(owner, part)
            except Exception:  # noqa: BLE001, S112
                continue
            if not isinstance(owner, type) or method not in getattr(
                owner, "__dict__", {}
            ):
                continue
            existing = _get_raw_attr(owner, method)
            code = _safe_code(_unwrap_descriptor(existing))
            if code is None:
                continue
            try:
                if (
                    _co_filename_matches(code.co_filename, source_path)
                    and id(owner) not in seen
                ):
                    targets.append((owner, True))
                    seen.add(id(owner))
            except Exception:  # noqa: BLE001, S112
                continue
    return targets


class _Bindings(list[tuple[Any, Any]]):
    """The bindings `_patch_module_qualified` took, as ``[(owner, saved)]``, plus how many it was REFUSED (#50)."""

    refused: int = 0


def _patch_module_qualified(
    _proof: _PatchProof,
    func_name: str | None,
    mutated_obj: Any,
    source_path: str | None,
    qualname: str | None = None,
) -> _Bindings:
    """Patch every module-level binding of the ORIGINAL function to the mutant.

    Requires `_PatchProof` (#19): this mutates process-global state, so calling it without the
    execution lock is a type error rather than a race nobody notices. See `_PatchProof`.

    Real-world suites call functions through the imported module
    (``import pkg as p; p.func(...)``) rather than a bare name in the test's
    globals. Patching only the test globals leaves those call sites pointing at
    the original, so the mutant is never exercised. This patches the function in
    its defining module *and* every module that re-exports it (``pkg.func``,
    ``import as`` aliases share the same module object), so module-qualified
    call sites hit the mutant.

    When ``qualname`` is class-qualified (``Class.method``), it ALSO patches the
    method on its owner class in the defining module. Without this, a suite that
    exercises a method via a factory (``make_thing(...).method()``) WITHOUT
    importing the class leaves the owner absent from the test namespace, so both
    the test-namespace patch and the module-level patch miss it and the mutant is
    never installed — a false "survivor" (an impact-map/patch blind spot, not a
    test gap).

    Matching on the original's ``__code__.co_filename == source_path`` means
    only the specific function under test is patched — unrelated same-named
    functions in other modules are left untouched. Returns ``[(target, saved)]``
    for restoration (``target`` is a module or an owner class; the caller restores
    ``func_name`` on it). No-ops (empty list) when ``source_path`` is unavailable,
    so the caller's behaviour and output are unchanged in that case.
    """
    if not func_name or not source_path:
        return _Bindings()

    # Reloads and late re-exports can change owners without changing sys.modules' size.
    patch_targets = _precompute_patch_targets(func_name, source_path, qualname)

    saved = _Bindings()
    for target, is_method in patch_targets:
        try:
            if is_method:
                existing = _get_raw_attr(target, func_name)
                setattr(
                    target, func_name, _preserve_descriptor_shape(existing, mutated_obj)
                )
                saved.append((target, existing))
            else:
                existing = getattr(target, func_name, None)
                setattr(target, func_name, mutated_obj)
                saved.append((target, existing))
        # BLE001: an owner that refuses the assignment (a metaclass-owned `__name__`, an immutable
        # type) simply keeps the original; counted, because a refusal is evidence that nothing was
        # installed there (#50)
        except Exception:  # noqa: BLE001
            saved.refused += 1
    return saved


def _co_filename_matches(co_filename: str | None, source_path: str | None) -> bool:
    """True when a code object's file is the function-under-test's source. `source_path` may be absolute
    OR project-RELATIVE (callers derive it from func_key = 'rel/path.py::Q'), while co_filename is
    absolute — so accept exact abspath equality OR an absolute co_filename ending in the normalized
    relative source_path. The relative match is bounded to a full path-segment suffix so 'a/b.py' does
    not match '.../xa/b.py'."""
    if not co_filename or not source_path:
        return False
    import os

    try:
        a = os.path.abspath(co_filename).replace("\\", "/")
        if a == os.path.abspath(source_path).replace("\\", "/"):
            return True
    # abspath raises TypeError for a non-path, ValueError for an embedded NUL, and
    # OSError when a relative path meets a deleted working directory
    except (OSError, TypeError, ValueError):
        return False
    rel = source_path.replace("\\", "/").lstrip("./")
    return bool(rel) and (a == rel or a.endswith("/" + rel))


# The holder scan's bounds (#18). It looks for references to the ORIGINAL that installing a mutant
# never rebinds, in module-level state only — where import-time captures live — and at most two
# levels below a module global: an object's field (`LENS = Lens(..., vote=fn)`) and a field inside a
# container (`MEMBERS = {name: Lens(..., read=fn)}`), the shapes measured in the field (Detective
# #77). A closure built at runtime, instance state, or deeper data is out of reach by design; the
# scan reports what it found, and `holder_not_found` says it found nothing — never that nothing is.
_HOLDER_SCAN_DEPTH = 2
_HOLDER_SCAN_WIDTH = 256  # items read from any one container, class, or object
_HOLDER_SCAN_BUDGET = 500_000  # values examined over the whole scan
_HOLDER_REPORT_LIMIT = 8  # holders reported per function


def _own_attr(obj: Any, name: str) -> Any:
    """``obj.__dict__[name]``, or None — read without running any ``__getattr__`` (#18).

    The scan walks every module in the process, and some hand back a proxy for ANY attribute name
    (the hazard `_safe_code` documents). Reading the instance dictionary directly can only find what
    was actually stored there — which is exactly where `functools.wraps` puts ``__wrapped__``.
    """
    try:
        namespace = object.__getattribute__(obj, "__dict__")
    # BLE001: an object whose dictionary cannot be read holds nothing this scan can name
    except Exception:  # noqa: BLE001
        return None
    return namespace.get(name) if isinstance(namespace, dict) else None


def _unwrapped_original(original_func: Any) -> Any:
    """The plain function a mutant stands in for: descriptors peeled, ``__wrapped__`` followed (#18).

    A caller may hand the engine the decorator's WRAPPER (Detective loads a target by module
    attribute); the references that matter are to the function the mutant replaces. None when no
    code object is reachable — there is then nothing a holder could hold.
    """
    current = _unwrap_descriptor(original_func)
    for _ in range(16):
        inner = _own_attr(current, "__wrapped__")
        if inner is None:
            break
        current = _unwrap_descriptor(inner)
    return current if _safe_code(current) is not None else None


def _holder_shape(value: Any, target: Any) -> str:
    """How calling or reading ``value`` reaches ``target`` (#18).

    ``""`` when it does not. ``"self"`` when it IS the original, or a bound/descriptor form of it.
    ``"wrapper"`` when it calls the original from inside — a ``__wrapped__`` chain, or a closure over
    it (a decorator written without `functools.wraps`). ``"captured"`` when it holds the original
    as bound data: a default argument, a `functools.partial`. Identity only (``is``), never ``==``:
    a user ``__eq__`` must not run, and must not be able to forge a match.
    """
    if value is target:
        return "self"
    try:
        if isinstance(value, (staticmethod, classmethod, types.MethodType)):
            return "self" if value.__func__ is target else ""
        if isinstance(value, functools.partial):
            held = (value.func, *value.args, *value.keywords.values())
            return "captured" if any(item is target for item in held) else ""
        if isinstance(value, type) or not callable(value):
            return ""
        return _callable_shape(value, target)
    # BLE001: an object that cannot be inspected holds nothing this scan can name
    except Exception:  # noqa: BLE001
        return ""


def _wraps(value: Any, target: Any) -> bool:
    """Whether ``value``'s ``__wrapped__`` chain reaches ``target`` (#18), read from the instance
    dictionaries `functools.wraps` writes, never through ``__getattr__``. Bounded: a chain is
    acyclic only by convention."""
    inner = _own_attr(value, "__wrapped__")
    for _ in range(16):
        if inner is None:
            return False
        if inner is target:
            return True
        inner = _own_attr(inner, "__wrapped__")
    return False


def _cell_holds(cell: Any, target: Any) -> bool:
    """Whether one closure cell holds ``target`` (#18); an empty cell holds nothing."""
    try:
        return cell.cell_contents is target
    except ValueError:
        return False


def _callable_shape(value: Any, target: Any) -> str:
    """`_holder_shape` for a plain callable (#18): ``"wrapper"`` when it calls ``target`` from
    inside — its ``__wrapped__`` chain, or a closure cell — and ``"captured"`` when a function holds
    it as a default argument, bound at definition, i.e. at import."""
    if _wraps(value, target):
        return "wrapper"
    if not isinstance(value, types.FunctionType):
        return ""
    if any(_cell_holds(cell, target) for cell in value.__closure__ or ()):
        return "wrapper"
    defaults = (*(value.__defaults__ or ()), *(value.__kwdefaults__ or {}).values())
    return "captured" if any(item is target for item in defaults) else ""


def _holder_children(value: Any) -> list[tuple[str, Any]]:
    """The ``(label, item)`` pairs one level inside ``value`` the holder scan reads (#18).

    Container elements, a class's own attributes, an object's fields — never a module (modules are
    scanned on their own) and never a callable's internals (its references are its SHAPE, read by
    `_holder_shape`). Bounded by `_HOLDER_SCAN_WIDTH` per value, and read without running any code
    the scanned objects define: containers through their BASE type's iteration (a subclass may
    override ``items``/``__iter__``), objects through their dictionaries and declared dataclass
    fields — never a ``__getattr__``, and never an arbitrary iterable (a generator would be spent).
    """
    if value is None or isinstance(
        value, (str, bytes, bytearray, int, float, complex, types.ModuleType)
    ):
        return []
    width = _HOLDER_SCAN_WIDTH
    try:
        if isinstance(value, dict):
            return [
                (f"[{key!r}]" if type(key) in (str, int) else "[…]", item)
                for key, item in itertools.islice(dict.items(value), width)
            ]
        if isinstance(value, (list, tuple)):
            base = list if isinstance(value, list) else tuple
            return [
                (f"[{i}]", item)
                for i, item in enumerate(itertools.islice(base.__iter__(value), width))
            ]
        if isinstance(value, (set, frozenset)):
            base_set = set if isinstance(value, set) else frozenset
            return [
                ("{…}", item)
                for item in itertools.islice(base_set.__iter__(value), width)
            ]
        if isinstance(value, type):
            return [
                (f".{name}", item)
                for name, item in itertools.islice(vars(value).items(), width)
                if not name.startswith("__")
            ]
        if callable(value):
            return []
        try:
            namespace = object.__getattribute__(value, "__dict__")
        except AttributeError:
            namespace = None
        if isinstance(namespace, dict):
            return [
                (f".{name}", item)
                for name, item in itertools.islice(namespace.items(), width)
            ]
        import dataclasses

        if dataclasses.is_dataclass(value):
            return [
                (f".{f.name}", object.__getattribute__(value, f.name))
                for f in dataclasses.fields(value)[:width]
            ]
    # BLE001: a value that cannot be walked holds nothing this scan can name
    except Exception:  # noqa: BLE001
        return []
    return []


def _install_rebinds(value: Any, source_path: str | None) -> bool:
    """Whether `_patch_module_qualified` rebinds a module binding of ``value`` under the target's
    name (#18): exactly its own rule — a code object whose file is the target's source."""
    code = _safe_code(value)
    return code is not None and _co_filename_matches(code.co_filename, source_path)


def _walk_holders(
    value: Any,
    target: Any,
    where: str,
    depth: int,
    found: list[dict[str, str]],
    budget: list[int],
    reached: tuple[str, str, str | None],
) -> None:
    """One level of the holder scan below a module global (#18).

    Anything inside a container, a class or an object that reaches the original is a CAPTURED copy:
    the install rebinds module attributes and the owner class's method, never data. The one exception
    is that owner: ``reached`` is (owner qualname, method name, source path), and the method the
    owner patch DOES rebind is skipped, exactly as `_patch_module_qualified` would rebind it.
    """
    owner, func_name, source_path = reached
    for label, item in _holder_children(value):
        budget[0] -= 1
        if budget[0] <= 0 or len(found) >= _HOLDER_REPORT_LIMIT:
            return
        if _holder_shape(item, target):
            if (
                isinstance(value, type)
                and owner
                and label == f".{func_name}"
                and getattr(value, "__qualname__", None) == owner
                and _install_rebinds(_unwrap_descriptor(item), source_path)
            ):
                continue
            found.append({"kind": "captured", "where": where + label})
        elif depth < _HOLDER_SCAN_DEPTH:
            _walk_holders(
                item, target, where + label, depth + 1, found, budget, reached
            )


def _holder_scan_order(home: Any, modules: list[Any], root: str) -> list[Any]:
    """The order the holder scan reads modules in, most likely holders first (#18).

    The target's own module (registries usually sit beside the function), then the modules whose
    file is under the project ``root``, then everything else — each group NEWEST first. Grouping by
    root matters under the budget: a project module that imports a library inserts it, and all its
    submodules, AFTER itself, so newest-first alone reads a library's internals before the project
    code that captured the target.
    """
    import os

    prefix = os.path.join(os.path.abspath(root), "") if root else ""

    def _in_project(mod: Any) -> bool:
        path = _own_attr(mod, "__file__")
        if not prefix or not isinstance(path, str):
            return False
        try:
            return os.path.abspath(path).startswith(prefix)
        # abspath raises for a non-path, an embedded NUL, or a deleted working directory
        except (OSError, TypeError, ValueError):
            return False

    rest = [m for m in reversed(modules) if m is not home and m is not None]
    ordered = [home] if home is not None else []
    return (
        ordered
        + [m for m in rest if _in_project(m)]
        + [m for m in rest if not _in_project(m)]
    )


def _original_holders(
    original_func: Any,
    func_name: str | None,
    qualname: str | None,
    source_path: str | None,
) -> tuple[list[dict[str, str]], str]:
    """Module-level references to the ORIGINAL that installing a mutant does not rebind (#18).

    The install rebinds by NAME and by CODE FILE: every module binding of ``func_name`` whose code
    lives in the target's source (`_patch_module_qualified`), the owner class's method, and each
    test's own binding. A test that reaches the original anyway reaches it through something else,
    and this names what, in module-level state:

      alias    -- a module binds the original under ANOTHER name (``from m import fn as alias``).
      wrapper  -- a callable bound in a module calls it from inside, and is not one the install
                  rebinds (a decorator's wrapper, whose code lives in the decorator's file).
      captured -- a container element, an object's or class's field, a default argument or a
                  partial holds it, within `_HOLDER_SCAN_DEPTH` levels of a module global.

    Each holder carries ``where`` it lives (``pkg.mod.NAME.field``), so a reader can go to it.
    Modules are read in `_holder_scan_order`. Returns ``(holders, scan)``: ``scan`` is ``complete``
    when every module was read, ``limit_reached`` when `_HOLDER_REPORT_LIMIT` holders were found
    first, ``budget_cut`` when `_HOLDER_SCAN_BUDGET` values ran out — said, so that "no holder
    found" over a cut scan is never read as "no holder". Private self-profile copies are skipped,
    as the install skips them.
    """
    target = _unwrapped_original(original_func)
    if target is None or not func_name:
        return [], "complete"
    import sys

    from Wesker.ci import _PROJECT_ROOT
    from Wesker.self_profile import PRIVATE_PREFIX

    owner = qualname.rsplit(".", 1)[0] if qualname and "." in qualname else ""
    reached = (owner, func_name, source_path)
    found: list[dict[str, str]] = []
    budget = [_HOLDER_SCAN_BUDGET]
    home = sys.modules.get(str(getattr(target, "__module__", "") or ""))
    for mod in _holder_scan_order(
        home, list(sys.modules.values()), _PROJECT_ROOT.get() or ""
    ):
        try:
            mod_name = object.__getattribute__(mod, "__name__")
            items = list(object.__getattribute__(mod, "__dict__").items())
        # BLE001/S112: sys.modules holds arbitrary objects; one that cannot be read holds nothing
        except Exception:  # noqa: BLE001, S112
            continue
        if not isinstance(mod_name, str) or _is_private_copy(mod_name, PRIVATE_PREFIX):
            continue
        for name, value in items:
            budget[0] -= 1
            if len(found) >= _HOLDER_REPORT_LIMIT:
                return found, "limit_reached"
            if budget[0] <= 0:
                return found, "budget_cut"
            shape = _holder_shape(value, target)
            if shape:
                if name == func_name and _install_rebinds(value, source_path):
                    continue
                kind = "alias" if shape == "self" else shape
                found.append({"kind": kind, "where": f"{mod_name}.{name}"})
            else:
                _walk_holders(
                    value, target, f"{mod_name}.{name}", 1, found, budget, reached
                )
    if len(found) >= _HOLDER_REPORT_LIMIT:
        return found, "limit_reached"
    return found, ("budget_cut" if budget[0] <= 0 else "complete")


#: Names the import system and the interpreter put in EVERY module namespace. A class attribute that
#: shares one of them (toolz's `Compose.__name__` property) must never be installed by rebinding it in
#: a test module's globals: that rebinds the TEST module's own `__name__`/`__doc__`/...
_MODULE_RESERVED_NAMES = frozenset(
    {
        "__name__",
        "__doc__",
        "__package__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
        "__builtins__",
        "__path__",
        "__annotations__",
    }
)


def bare_binding_standing(func_name: str) -> str:
    """Whether a bare name may be rebound in a test's namespace as an install site (#50, pure — pinned).

    The bare-name strategies of `_patch_mutant_into_test` (closure cell, test globals, test module) run
    when the qualified owner was not found in the test's namespace. For a name every module namespace
    already carries (`__name__`, `__doc__`, ...) they would find the TEST module's own entry and replace
    it with the mutant: the mutant then reads as "installed" (so a refused binding read `not_entered`),
    and the unrelated test, whose module name is now a function, crashes and is credited as a kill.

      "module_reserved"  the name is one the import system gives every module: never a binding site.
      "bindable"         any other name: the strategies below apply as before.
    """
    return "module_reserved" if func_name in _MODULE_RESERVED_NAMES else "bindable"


def install_standing(
    ran: int,
    module_bindings: int,
    patched_tests: int,
    injected_tests: int,
    refused_bindings: int,
) -> str:
    """Whether the in-process evaluation installed the mutant, and whether that is KNOWN (#50, pure — pinned).

    The isolated worker has always recorded `installed = patched or module_saved`; the in-process
    result carried the dataclass default `True`, so a mutant whose every binding was REFUSED read
    `not_entered` (installed, never called) instead of `not_installed`. An install site is a module/owner
    rebinding, a rebinding in a test's namespace, or the mutant passed to a test as its argument.

      "unobserved"      ``ran <= 0``: no test ran, so nothing can be said (the synthesis path keeps its
                        pre-#18 reading, a plain survivor).
      "installed"       at least one site took the mutant.
      "not_installed"   tests ran, no site took the mutant, and at least one binding was REFUSED: the
                        original stayed bound, positively observed.
      "not_proven"      tests ran and nothing took the mutant, but nothing refused either (a decorator
                        wrapper the install skips; a test that reaches the target some other way). The
                        absence of a site is not a refusal, so this keeps the pre-existing reading
                        (`not_entered` by cause) rather than claiming `not_installed`.
    """
    if ran <= 0:
        return "unobserved"
    if module_bindings > 0 or patched_tests > 0 or injected_tests > 0:
        return "installed"
    return "not_installed" if refused_bindings > 0 else "not_proven"


def _patch_mutant_into_test(
    _proof: _PatchProof,
    test_fn: Callable[..., None],
    qualname: str | None,
    mutated_obj: Any,
) -> tuple[bool, Any, Any]:
    """`_patch_mutant_into_test_ex` without the refusal flag: (patched, saved_original, patch_target)."""
    patched, saved, target, _refused = _patch_mutant_into_test_ex(
        _proof, test_fn, qualname, mutated_obj
    )
    return patched, saved, target


def _patch_mutant_into_test_ex(
    _proof: _PatchProof,
    test_fn: Callable[..., None],
    qualname: str | None,
    mutated_obj: Any,
) -> tuple[bool, Any, Any, bool]:
    """Patch mutated function into the test's namespace, and say whether a binding was REFUSED (#50).

    Requires `_PatchProof` (#19) — see there.

    Tries __globals__ first (works for dynamically imported modules),
    then falls back to inspect.getmodule.

    Returns (patched, saved_original, patch_target, refused) where patch_target
    is either a dict (__globals__) or a module object, and ``refused`` is True when a binding site
    was found and would not take the mutant (a metaclass-owned name, an immutable owner, a module
    attribute): that is a positive observation of non-installation, which a mere absence is not.
    """
    if not qualname:
        return False, None, None, False

    func_name = qualname.split(".")[-1]

    # Primary: use __globals__ — the test function's defining module globals.
    # Works for bound methods, regular functions, and dynamically imported modules.
    test_globals = getattr(test_fn, "__globals__", None)
    # For bound methods, __globals__ is on the underlying function
    if test_globals is None:
        underlying = getattr(test_fn, "__func__", None)
        if underlying is not None:
            test_globals = getattr(underlying, "__globals__", None)

    closure_bindings = _get_closure_bindings(test_fn)

    import inspect

    test_module = inspect.getmodule(test_fn)

    owner = _resolve_qualified_owner(
        test_globals, closure_bindings, test_module, qualname
    )
    if owner is not None and hasattr(owner, func_name):
        # W#38: the owner was resolved, so the owner is the only correct binding site. When it
        # cannot take the binding the mutant is NOT INSTALLED — never a crash that ends the whole
        # file's profile, and never a fall-through to the bare-name strategies below, which for a
        # name like `__name__` would rebind the TEST module's own `__name__` global.
        if _metaclass_owns_name(owner, func_name):
            return False, None, None, True
        saved = _get_raw_attr(owner, func_name)
        try:
            setattr(owner, func_name, _preserve_descriptor_shape(saved, mutated_obj))
        except (TypeError, AttributeError):
            # An immutable type, a slot or read-only attribute, a descriptor that validates its
            # value: the original stays bound, so nothing must be restored either.
            return False, None, None, True
        return True, saved, owner, False

    if bare_binding_standing(func_name) == "module_reserved":
        # #50: no owner took the binding, and the bare name is the test module's own attribute.
        return False, None, None, True

    closure_cell = _find_closure_cell(closure_bindings, func_name)
    if closure_cell is not None:
        saved = closure_cell.cell_contents
        closure_cell.cell_contents = _preserve_closure_binding_shape(saved, mutated_obj)
        return True, saved, ("closure_cell", closure_cell), False

    if test_globals is not None and func_name in test_globals:
        saved = test_globals[func_name]
        test_globals[func_name] = _preserve_closure_binding_shape(saved, mutated_obj)
        return True, saved, test_globals, False

    # Fallback: inspect.getmodule (works for regular module-level functions)
    if test_module is not None and hasattr(test_module, func_name):
        saved = getattr(test_module, func_name)
        setattr(
            test_module, func_name, _preserve_closure_binding_shape(saved, mutated_obj)
        )
        return True, saved, test_module, False

    return False, None, None, False


def _resolve_qualified_owner(
    test_globals: dict[str, Any] | None,
    closure_bindings: list[tuple[str, Any, Any]],
    test_module: Any,
    qualname: str,
) -> Any:
    """Resolve the owning object for a qualified symbol like ``Class.method``."""
    if "." not in qualname:
        return None

    import inspect

    owner_parts = qualname.split(".")[:-1]
    root_name = owner_parts[0]
    candidates: list[Any] = []
    seen: set[int] = set()

    def _add_candidate(obj: Any) -> None:
        if obj is None:
            return
        marker = id(obj)
        if marker in seen:
            return
        seen.add(marker)
        candidates.append(obj)

    def _add_from_value(value: Any) -> None:
        if value is None:
            return
        if inspect.ismodule(value) and hasattr(value, root_name):
            _add_candidate(getattr(value, root_name))
            return
        if isinstance(value, type):
            if value.__name__ == root_name:
                _add_candidate(value)
            return
        bound_self = getattr(value, "__self__", None)
        if bound_self is not None:
            owner = bound_self if isinstance(bound_self, type) else type(bound_self)
            if getattr(owner, "__name__", "") == root_name:
                _add_candidate(owner)
            return
        owner_type = type(value)
        if getattr(owner_type, "__name__", "") == root_name:
            _add_candidate(owner_type)

    for _, value, _ in closure_bindings:
        _add_from_value(value)

    if test_globals is not None:
        _add_candidate(test_globals.get(root_name))
        for value in test_globals.values():
            _add_from_value(value)

    if test_module is not None and hasattr(test_module, root_name):
        _add_candidate(getattr(test_module, root_name))

    for candidate in candidates:
        current = candidate
        for part in owner_parts[1:]:
            if not hasattr(current, part):
                current = None
                break
            current = getattr(current, part)
        if current is not None:
            return current
    return None


def _get_closure_bindings(test_fn: Callable[..., None]) -> list[tuple[str, Any, Any]]:
    """Extract ``(freevar_name, value, cell)`` bindings from a test closure."""
    underlying = getattr(test_fn, "__func__", test_fn)
    cells = getattr(underlying, "__closure__", None) or ()
    code = getattr(underlying, "__code__", None)
    freevars = getattr(code, "co_freevars", ())

    bindings: list[tuple[str, Any, Any]] = []
    for name, cell in zip(freevars, cells, strict=False):
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        bindings.append((name, value, cell))
    return bindings


def _find_closure_cell(
    closure_bindings: list[tuple[str, Any, Any]],
    func_name: str,
) -> Any:
    """Find the closure cell that directly binds a symbol name."""
    for name, _, cell in closure_bindings:
        if name == func_name:
            return cell
    return None


def _metaclass_owns_name(owner: Any, name: str) -> bool:
    """Whether assigning ``name`` on the class ``owner`` lands on its METACLASS, not the class (W#38).

    ``setattr(cls, name, value)`` consults ``type(cls)``'s MRO first, and a DATA descriptor found
    there (one whose type defines ``__set__``) takes the assignment instead of ``cls.__dict__``.
    ``type`` owns ``__name__``, ``__qualname__``, ``__doc__``, ``__module__`` and ``__bases__`` that
    way, so a class body that defines a property named ``__name__`` (toolz's ``Compose``) can never
    have that entry rebound: the assignment reaches ``type.__name__``'s setter, which accepts only a
    str (measured: "can only assign string to Compose.__name__, not 'function'"), and the same lookup
    is why ``Compose.__name__`` reads the class's own name rather than the property. Ordinary method
    names (``__call__``, ``__init__``) are non-data slots on ``type`` and stay rebindable.
    """
    if not isinstance(owner, type):
        return False
    for klass in type(owner).__mro__:
        attr = klass.__dict__.get(name)
        if attr is not None and hasattr(type(attr), "__set__"):
            return True
    return False


def _get_raw_attr(owner: Any, attr_name: str) -> Any:
    """Get the raw stored attribute to preserve descriptor identity."""
    from collections.abc import Mapping

    namespace = getattr(owner, "__dict__", None)
    if isinstance(namespace, Mapping) and attr_name in namespace:
        return namespace[attr_name]
    return getattr(owner, attr_name)


def _unwrap_descriptor(obj: Any) -> Any:
    """Extract the underlying callable from classmethod/staticmethod wrappers."""
    if isinstance(obj, (classmethod, staticmethod)):
        return obj.__func__
    return obj


def _entry_probe(fn: Any) -> Any:
    """Wrap a compiled mutant so that ENTERING it is observable (issue #18).

    Installing a mutant and the test CALLING it are different events, and the engine could
    only see the first. `_patch_mutant_into_test` returns a bool meaning "an attribute was
    rebound somewhere", which says nothing about the call path: a decorator, `lru_cache`,
    `functools.partial`, a closure cell, a registry list or an object field can all hold the
    ORIGINAL while the namespace holds the mutant. The test then passes for the honest reason
    that nothing changed, and the mutant is reported as a surviving specification gap — a
    statement about the user's tests derived from a fact about ours.

    A wrapper rather than a tracer: `line_coverage` already owns per-line tracing and is
    documented as the dominant wall-clock cost of a run, so paying it per mutant per test is
    not affordable. This costs one call frame and one attribute store per invocation. It is
    also not an AST-injected marker, which would shift `mutant.mutated_line` — the key
    `_build_test_scope` scopes on.

    A real function, not a callable object: the unpatched path injects the mutant positionally
    (`test_fn(mutated_func)`) and `_preserve_descriptor_shape` may re-wrap it in
    `classmethod`/`staticmethod`, both of which want ordinary function shape. `__code__` is
    deliberately NOT copied across — it would make the probe run the mutant's code without
    passing through the recorder, which is the entire point.
    """

    def probe(*args: Any, **kwargs: Any) -> Any:
        probe.entered = True  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
        return fn(*args, **kwargs)

    from functools import update_wrapper

    probe.entered = False  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
    probe.__name__ = getattr(fn, "__name__", "mutant")
    probe.__qualname__ = getattr(fn, "__qualname__", probe.__name__)
    probe.__doc__ = getattr(fn, "__doc__", None)
    probe.__module__ = getattr(fn, "__module__", probe.__module__)
    # Preserve unwrapping without reading deferred annotations or overwriting the entry marker.
    update_wrapper(
        probe,
        fn,
        assigned=("__name__", "__qualname__", "__doc__", "__module__"),
        updated=(),
    )
    return probe


def _preserve_descriptor_shape(original: Any, mutated_obj: Any) -> Any:
    """Wrap the mutant to match the original descriptor semantics.

    A classmethod mutant can arrive here already BOUND: accessing ``Class.method`` for a
    ``@classmethod`` yields a bound ``method`` object with ``cls`` captured (signature ``(n)``, not
    ``(cls, n)``). Wrapping THAT in ``classmethod(...)`` binds ``cls`` a SECOND time, so the patched
    call passes an extra positional and raises ``TypeError`` — which the runner reads as a spurious
    ``crash`` instead of the ``assertion`` that would credit the kill, and every such classmethod
    mutant then reads as a false survivor (issue #25: a method target's kills weren't counted). So
    peel a bound method to its underlying function before re-wrapping, so ``cls``/``self`` is bound
    exactly once. A raw classmethod/staticmethod mutant is still returned as-is (already the right
    shape); a plain function is unchanged."""
    raw = (
        mutated_obj.__func__
        if isinstance(mutated_obj, types.MethodType)
        else _unwrap_descriptor(mutated_obj)
    )
    if isinstance(original, classmethod):
        if isinstance(mutated_obj, classmethod):
            return mutated_obj
        return classmethod(raw)
    if isinstance(original, staticmethod):
        if isinstance(mutated_obj, staticmethod):
            return mutated_obj
        return staticmethod(raw)
    return raw


def _preserve_closure_binding_shape(original: Any, mutated_obj: Any) -> Any:
    """Wrap the mutant to match common closure-bound callable shapes."""
    if isinstance(original, types.MethodType):
        return types.MethodType(_unwrap_descriptor(mutated_obj), original.__self__)
    return _unwrap_descriptor(mutated_obj)


def _unpatch_mutant(
    _proof: _PatchProof,
    patched: bool,
    saved: Any,
    patch_target: Any,
    func_name: str | None,
) -> None:
    """Restore the original function after mutation evaluation.

    Requires `_PatchProof` (#19). RESTORING is as lock-sensitive as patching: an unguarded
    restore is what let one thread hand another thread's test the ORIGINAL body mid-run
    (measured: `('b', 0.5, 2)`).
    """
    if not patched or saved is None or func_name is None:
        return
    if isinstance(patch_target, dict):
        patch_target[func_name] = saved
    elif (
        isinstance(patch_target, tuple)
        and len(patch_target) == 2
        and patch_target[0] == "closure_cell"
    ):
        patch_target[1].cell_contents = saved
    else:
        setattr(patch_target, func_name, saved)


# Adaptive per-mutant timeout (#13): a single mutant's allowance is derived from how fast the
# ORIGINAL runs the same tests, not a flat cap — so a millisecond-scale function's runaway mutant
# is cut in milliseconds, not seconds. The multiplier tolerates legitimate variance and slower
# mutant paths; the floor absorbs thread/patch startup and timer granularity. Both are calibration
# targets tested against the corpus (see the #13 regression tests), not magic constants.
_MUTANT_ALLOWANCE_FLOOR_MS = 50.0
_MUTANT_ALLOWANCE_MULTIPLIER = 50.0


def _adaptive_allowance(
    baseline_ms: float | None,
    cap_ms: float,
    remaining_ms: float,
    slowdown: float = 1.0,
) -> float:
    """The wall-clock a single UNARMED mutant observation gets (#13, W#27, pure — pinned).

    ``baseline_ms`` is the ORIGINAL's live runtime over the same tests, or None when no trustworthy
    baseline exists (no original, or a red one) — then fall back to the configured cap rather than
    invent precision. The allowance is at least the floor and at most the cap, and it NEVER exceeds
    ``remaining_ms``, the remaining aggregate deadline, which is always the final upper bound.

    ``slowdown`` is the calibrated factor of the liveness bound (`monitoring.harness_slowdown`). The
    floor and the cap are reference-machine milliseconds, and without the factor they were the one
    part of this wall that did not move with the machine: a slow machine met the floor, and the cap,
    sooner in proportion to its work and read a terminating mutant `undetermined`. The multiplier
    needs none: the baseline it multiplies was measured live on this machine. ``remaining_ms`` is a
    real deadline and is never scaled. A factor below 1 is read as 1.
    """
    scale = max(slowdown, 1.0)
    cap = cap_ms * scale
    if baseline_ms is None:
        base = cap
    else:
        base = max(
            _MUTANT_ALLOWANCE_FLOOR_MS * scale,
            baseline_ms * _MUTANT_ALLOWANCE_MULTIPLIER,
        )
    return min(base, cap, remaining_ms)


def _unbounded_ceiling_ms(per_mutant_timeout_ms: float) -> float:
    """The stand-in for "no aggregate deadline" in an allowance, in ms (W#27).

    Where the caller set no deadline the per-mutant ask stood in for the remaining time, so the cap
    was also the ceiling above it. It is reference time like the cap, and follows the same slowdown;
    left unscaled it would hold a slow machine's scaled cap back to the reference one.
    """
    from Wesker.monitoring import machine_slowdown

    return per_mutant_timeout_ms * max(machine_slowdown()[0], 1.0)


def _machine_allowance(
    baseline_ms: float | None, cap_ms: float, remaining_ms: float
) -> float:
    """`_adaptive_allowance` under this machine's calibrated slowdown (W#27)."""
    from Wesker.monitoring import machine_slowdown

    return _adaptive_allowance(baseline_ms, cap_ms, remaining_ms, machine_slowdown()[0])


def _stretched_wall_ms(wall_ms: float) -> float:
    """A reference-time wall, stretched by this machine's calibrated slowdown (W#27).

    The baseline passes run every test of the suite against the unmutated function under a per-test
    wall. A fixed wall there decides whether a test "fails on current code": a slow machine reached
    it with a test that passes on a fast one and the run ended FAILING NOW, a verdict about the
    suite that was really a verdict about the machine.
    """
    from Wesker.monitoring import machine_slowdown

    return wall_ms * max(machine_slowdown()[0], 1.0)


def _original_count_wall_ms(timeout_ms: float) -> float:
    """The wall the ORIGINAL's counted run of a test gets, in ms (W#27).

    A reference-time floor stretched by the calibrated slowdown, like every other wall that can
    decide a verdict: an original that reaches the wall is `original_undetermined` and leaves its
    test unarmed, so a fixed wall made whether a test is budgeted depend on the machine.
    """
    return _stretched_wall_ms(max(timeout_ms, _ORIGINAL_COUNT_FLOOR_MS))


def _live_collection_identity() -> tuple[
    str, tuple[str, ...], tuple[tuple[str, str], ...]
]:
    """The live session's module-identity standing, conflicting names, and node-ID proof basis (#58).

    Defensive throughout: this describes a measurement and must never break one. No manifest —
    an older Wesker, a direct-call path that never collected, an import that failed — yields
    ``unobserved`` with an empty basis, which changes no verdict.

    The proof basis is the admissible manifest's items as ``(node_id, origin_digest)`` — the runner's
    own address for each selected test plus its content digest, so a certificate can freeze the exact
    items pytest collected instead of a file set re-derived from the kill matrix. Surfaced whenever the
    manifest is admissible; a consumer freezes on it only when the standing is ``confirmed``
    (``collection_conflicts`` empty), never when ``ambiguous``.
    """
    try:
        from .pytest_discovery import current_measurement_scope, last_session_manifest
        from .session_manifest import (
            collection_identity_standing,
            manifest_admissibility,
        )

        manifest = last_session_manifest()
        scope = current_measurement_scope() or 0
    # BLE001: describing the run must not fail the run
    except Exception:  # noqa: BLE001
        return "unobserved", (), ()
    # Admit the manifest only if THIS live session captured it (#26). A prior project's collection
    # left in the ContextVar, or a collect-only manifest never stamped by a live session, is
    # inadmissible — and inadmissible reads as `unobserved`, exactly as a missing manifest does,
    # so the pre-flight prediction stands alone and no measurement is authorized on another
    # session's collection.
    manifest_scope = getattr(manifest, "scope", 0) if manifest is not None else 0
    if manifest is None or manifest_admissibility(manifest_scope, scope) != "admit":
        return "unobserved", (), ()
    conflicts = tuple(getattr(manifest, "conflicting_modules", ()) or ())
    # The runner's own node-ID basis: each admissible item by (node_id, content digest).
    basis = tuple(
        (it.node_id, it.origin_digest)
        for it in (getattr(manifest, "items", ()) or ())
        if it.node_id
    )
    return collection_identity_standing(True, conflicts), conflicts, basis


def _measurement_gateable(
    base_gateable: bool,
    all_contained: bool,
    budget_ok: bool,
    identity_unambiguous: bool = True,
    fast_shape_ok: bool = True,
    deterministic_ok: bool = True,
) -> bool:
    """Whether a profiling result may gate a downstream verdict (COMPLETE, auto-apply, CI).

    A gateable result must be COMPLETE and VALID. ``base_gateable`` is the coverage-depth basis —
    an exhaustive/profiled run, not a sampled one. ``all_contained`` is False when any timed-out
    worker could not be stopped (#14). ``budget_ok`` is False when the aggregate or memory budget
    was cut (#13). ``identity_unambiguous`` is False when the live collection resolved a dotted
    module name to more than one file (#58) — the counts may be perfectly measured and still be
    about the wrong copy of the code, which no other conjunct here can see. ``fast_shape_ok`` is
    False when this ran in the in_process FAST mode over a NON-hermetic test shape (#19) — a
    subprocess/thread/signal/custom-collector the mode's thread-abandon cannot contain — so the
    counts may be perturbed by state the run could not isolate; the isolated mode passes True here
    because a whole process is killable. ``deterministic_ok`` is False when a repeated fresh baseline
    disagreed on outcome or covered lines (#19) — an unrepeatable baseline cannot ground a verdict.
    Any one False makes the counts a floor, not a verdict.

    Defaults True so a caller that has not OBSERVED a conjunct keeps its previous meaning; an
    unasked question must not become a refusal.
    """
    return (
        base_gateable
        and all_contained
        and budget_ok
        and identity_unambiguous
        and fast_shape_ok
        and deterministic_ok
    )


def _measure_scoped_baseline(
    test_functions: list[Callable[..., None]],
    original_func: Callable[..., Any] | None,
    cap_ms: float,
) -> tuple[float | None, str]:
    """The ORIGINAL's live wall-clock over ``test_functions``, UNTRACED like the mutant loop, for
    sizing an adaptive per-mutant allowance (#13), AND the id of the test whose probe went
    uncontained ("" when none did; W#29 named it, it was a bool).

    The clock is None when there is no trustworthy baseline — no original, no tests, or a test
    that does not pass cleanly on the original (a red baseline is not a clock). Each test is
    bounded by ``cap_ms`` so a pathological baseline test cannot hang the sizing itself.

    The second element exists because #13's fix introduced this function and gave it a single
    ``float | None`` channel, so an uncontained probe here — a live worker — was indistinguishable
    from the benign "this baseline is red, fall back to the configured cap". A sizing failure is
    recoverable; a containment failure is not, and folding the second into the first is how a
    fix for one issue opened a new door into another (#14).
    """
    if original_func is None or not test_functions:
        return None, ""
    from Wesker.ci import callable_test_id

    t0 = time.monotonic()
    for test_fn in test_functions:
        disposition = baseline_probe_disposition(
            _run_test_with_timeout(test_fn, original_func, True, cap_ms)
        )
        if disposition == "uncontained":
            return None, callable_test_id(test_fn)
        if disposition != "usable":
            return None, ""
    return _elapsed(t0), ""


# PROCESS-WIDE EXECUTION LOCK (#19). Mutant evaluation monkey-patches a module global, runs a
# test against it, and restores it. That sequence is only correct if nothing else patches the
# same namespace in between, and until now nothing enforced it: two concurrent profiles (MCP and
# CLI, or two MCP requests) patched and restored across one another.
#
# MEASURED, two threads evaluating different mutants of one function, 5/5 runs. Thread B's mutant
# was "replace return with None", so under its own mutant the target returns None. It observed
# None in ZERO runs -- it saw thread A's arithmetic mutant (0.5) every time, and in 2 of 5 runs
# the value CHANGED mid-test (0.5 then 2, A's mutant then the restored original). Every result
# thread B recorded was a verdict about a body that was never installed for it: a survivor of a
# mutant that never ran, or a kill earned by someone else's code.
#
# RLock, not Lock, and the deviation from #19's "non-reentrant" wording is deliberate. The race
# being closed is BETWEEN THREADS, and an RLock blocks other threads exactly as a Lock does. A
# plain Lock additionally deadlocks a thread that re-enters -- which is reachable here, because
# Wesker profiles code, and the code under analysis can be Wesker (the dogfood path). Trading a
# silent cross-thread corruption for a silent self-deadlock is not an improvement. Nested
# patch/restore on ONE thread is sequential rather than torn, and is a separate concern.
_EXECUTION_LOCK = threading.RLock()


class _PatchProof:
    """Evidence that the execution lock is held. Required to mutate a global namespace.

    THE LOCK ALONE IS A RUNTIME GUARANTEE WITH NO STATIC HALF. Serializing `evaluate_mutant`
    closes the race that exists; it does nothing about the next patch site someone adds, which
    is how this defect arrived in the first place. Requiring proof makes an unguarded patch a
    TYPE ERROR — `ty` rejects the call before it can run.

    Measured on a probe: passing `None`, a bare `object()`, or the guard itself where a proof is
    required are all caught. Forging one (`_PatchProof()` written out by hand) is NOT caught, and
    cannot be in Python. That is the honest limit — the pattern converts "did someone forget the
    lock?" from invisible into visibly deliberate. An omission nobody can see becomes a line a
    reviewer reads.

    IT PAID FOR ITSELF IMMEDIATELY. Adding it surfaced `_baseline_failures`, which patches the
    same namespaces through the same helpers and is NOT `evaluate_mutant`, so the serializing
    decorator never covered it — the sibling-path miss, again.
    """

    __slots__ = ()


@contextlib.contextmanager
def _execution_guard(timeout_s: float | None = None) -> Iterator[_PatchProof]:
    """Hold the process-wide execution lock and yield proof of it.

    Re-entrant by construction (`_EXECUTION_LOCK` is an RLock), so a coarse holder such as
    `evaluate_mutant` and the fine-grained patch sites inside it nest without deadlock.

    `timeout_s=None` -- the default, and every pre-existing caller -- is UNBOUNDED. The bound is
    OPT-IN because one consumer is a pytest HOOKWRAPPER
    (`_isolated_worker._MutantPlugin.pytest_runtest_call`), where raising before its `yield` is a
    hard pluggy error rather than a refusal anyone can read -- and it runs in its own process,
    where the acquire is uncontended and a bound would never fire.

    BOTH BRANCHES TAKE THE LOCK THROUGH `acquire_unstranded` AND RECORD ENTRY INSIDE THE `try`
    THAT RELEASES IT (W#29). This branch once kept a bare `with _EXECUTION_LOCK:` on the belief
    that `with` arms its exit handler as part of the statement. That held through 3.13 (one
    BEFORE_WITH opcode) and is false on 3.14, which compiles the statement to
    `LOAD_SPECIAL __enter__; CALL 0` and begins the protected range only after that call's own
    eval-breaker check. That check is where an injection made while a worker waited here lands,
    with the lock already held: the orphan below (interrupt's STRANDED LOCK, measured 50/50 on
    3.14). The handler in `acquire_unstranded` gives that lock back.

    WHERE A BOUND STILL MATTERS: a worker parked here is exactly the thread `interrupt`'s BOUNDARY
    describes -- blocked outside the interpreter, executing no bytecode, so an `abandon` injection
    cannot land until the acquire returns ON ITS OWN, and the abandoner must report it uncontained
    meanwhile. Giving up on a budget is what lets such a worker unwind on time, which is why the
    in-process caller passes its own.

    BOTH branches refuse a nested measurement first (#28, `_refuse_nested_measurement`): a bound
    stops a hopeless wait by losing the race, but a worker whose own measurement holds the lock
    cannot win it at any length, and the unbounded acquire would wait for it forever.
    """
    if timeout_s is None:
        _refuse_nested_measurement()
        acquire_unstranded(_EXECUTION_LOCK)
    else:
        _acquire_execution_lock(probe_s=timeout_s, wait_s=0.0)
    try:
        _note_lock_entry()
        try:
            yield _PatchProof()
        finally:
            _note_lock_exit()
    finally:
        _EXECUTION_LOCK.release()


def _held_patch_proof() -> _PatchProof:
    """Proof for a caller that ALREADY holds the lock — e.g. anything under `@_serialized`.

    VERIFIES the claim instead of trusting it. A token handed to a thread that does not hold the
    lock would make the type signature a lie, which is worse than no signature: the reader would
    be entitled to believe the call site was checked. `_is_owned()` is private, and it is also
    the only way to ask the question; the alternative is a proof that means nothing.

    This also narrows the forging hole the probe measured. `_PatchProof()` can still be written
    out by hand, but every path this module offers requires actually holding the lock.
    """
    if not _EXECUTION_LOCK._is_owned():  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
        raise RuntimeError(
            "patch proof requested without holding the execution lock (#19): "
            "wrap the call in `with _execution_guard() as proof:`"
        )
    return _PatchProof()


class ExecutionLockUnavailable(RuntimeError):
    """The execution lock could not be taken, carrying WHY as a named code.

    Raised instead of blocking forever. A lock that can block forever is UNCLASSIFIED BEHAVIOUR
    inside the engine -- the one state this project refuses -- and no cooperative deadline can
    bound it, because a thread parked in an acquire never runs the check. Measured 2026-09-10:
    a converge on a Wesker-internal target sat for 600s at 2.11s of CPU, and the documented
    300s aggregate wall never fired.

    `disposition` is one of `execution_lock_disposition`'s codes and `owner_tid` names the
    holder. The engine reports the fact; deciding what an operator should be TOLD belongs to
    the caller, not here.
    """

    def __init__(self, disposition: str, owner_tid: int) -> None:
        super().__init__(
            f"execution lock unavailable: {disposition} (owner_tid={owner_tid})"
        )
        self.disposition = disposition
        self.owner_tid = owner_tid


# Written under the lock, cleared on the last release. This exists because CPython's RLock
# exposes no owner: `_is_owned()` answers only about the CURRENT thread, and the repr is not a
# contract. Without a record there is no way to tell an ORPHANED lock from ordinary contention,
# and those two have OPPOSITE remedies -- wait, versus waiting can never work.
_LOCK_OWNER_TID = 0
_LOCK_DEPTH = 0

# Probe briefly, then classify; only genuine contention pays the long wait. The orphan case is
# refused at the probe because no amount of waiting can resolve it.
_LOCK_PROBE_S = 5.0
# MUST stay well under the caller's aggregate deadline, or the diagnosis is unreachable. Set to
# 300.0 first -- the same value as Detective's default `--deadline` -- and MEASURED 2026-09-10:
# the deadline always won, the run ended `⚠ CUT — aggregate deadline exhausted` at 351s, and the
# remedy it printed was "re-run with a larger wall", which for a lock that will never come free is
# advice that makes things worse. A named refusal nobody can reach is not a refusal. The wait's
# real job is riding out TRANSIENT contention, which is seconds; 30s is generous for that and
# leaves the classification reachable inside any sane budget.
_LOCK_WAIT_S = 30.0

# The NESTED guard's bound, and it measures something different from the two above. Those bound a
# caller that wants the lock and will use it. This one bounds a caller that must LOSE A RACE: a
# thread parked in a contended acquire cannot receive `abandon`'s injection until the acquire
# returns on its own, at which point it holds the lock and dies owning it. Being short is the
# whole mechanism -- there is no length at which waiting becomes the right answer, because the
# holder is `evaluate_mutant` keeping it for an entire evaluation.
#
# It was first set to the caller's own `timeout_ms`, which LOOKED derived and was merely related:
# that budget measures running a test, not losing a race. MEASURED cost of that mistake on
# `_baseline_failures` itself: 4.2 mutants/s -> 38.9 s/mutant, ~160x, all of it spent waiting for
# a lock that was never going to be free. Detective trades ceiling for tractability by doctrine;
# it does not trade tractability for a number that sounded principled.
_NESTED_GUARD_S = 0.05


def parse_lock_owner(text: str) -> int:
    """The owning thread id named in an RLock's repr, or 0 when none can be read.

    (#19, pure -- pinned) CPython renders a held RLock as
    `<locked _thread.RLock object owner=6147403776 count=1 at 0x...>`. That is the ONLY channel
    reporting the true owner: `_is_owned()` answers solely about the calling thread, and there is
    no public accessor.

    Total over `str` and deliberately not a regex, so every branch is reachable from a literal.
    An unreadable repr returns 0 -- the same value as "nothing recorded" -- because a parse that
    guessed would be worse than one that abstains: 0 routes to the channels that do not depend on
    it rather than to a fabricated owner.
    """
    marker = "owner="
    start = text.find(marker)
    if start < 0:
        return 0
    digits = start + len(marker)
    end = digits
    while end < len(text) and text[end].isdigit():
        end += 1
    if end == digits:
        return 0
    return int(text[digits:end])


def execution_lock_disposition(
    acquired: bool,
    owner_tid: int,
    repr_owner: int,
    self_tid: int,
    live_tids: tuple[int, ...],
) -> str:
    """Why a bounded acquire of the process-wide execution lock ended as it did.

    (#19, pure -- pinned) FOUR facts, not one failure. A bare "could not acquire" would collapse
    states whose remedies are opposite, which is the conflation this module exists to refuse:

      acquired            -- the caller holds it; proceed.
      held_by_live_thread -- genuine contention. A live thread owns it and will release; waiting
                             longer is the correct response.
      orphaned            -- nobody who could release it is alive. Waiting is futile BY
                             CONSTRUCTION, and a longer bound only makes the hang longer.
      free_but_unacquired -- the bound expired, no owner is recorded, and other threads are
                             alive. Neither remedy is established; the measurement itself is
                             untrustworthy (a second lock object, or a holder still inside the
                             unrecorded window below).

    TWO INDEPENDENT ORPHAN CHANNELS, because neither alone is sufficient:

      the RECORD -- an owner was noted and that thread is gone. Precise, but blind to a thread
      that died in the window between `acquire()` returning and the record being written.
      MEASURED 2026-09-10: that window is exactly where this defect lands, because the async
      exception is already PENDING while the thread sleeps in a contended acquire, so delivery
      the instant the acquire succeeds is certain rather than raced. The record read 0 while the
      lock's own repr named a dead owner.

      SOLE SURVIVOR -- the caller is the only live thread and still cannot acquire. Then the
      holder is definitionally not alive, whatever the record says. Sound with no dependence on
      the record, and it is what catches the measured case. It is not complete: an orphan is
      invisible to it while any other thread happens to be running. Both channels are checked
      because each covers what the other misses; neither is presented as a proof of the other.

    `owner_tid` is 0 when no owner is recorded. `live_tids` is the set of thread ids that
    currently exist, `self_tid` the caller's own. All supplied by the caller: this decision reads
    no process state, which is what makes it a total function over literals rather than a
    snapshot of a race.
    """
    if acquired:
        return "acquired"
    known = tuple(tid for tid in (owner_tid, repr_owner) if tid)
    if any(tid not in live_tids for tid in known):
        return "orphaned"
    if not tuple(tid for tid in live_tids if tid != self_tid):
        return "orphaned"
    if known:
        return "held_by_live_thread"
    return "free_but_unacquired"


def nested_acquire_disposition(
    owner_tid: int,
    repr_owner: int,
    self_tid: int,
    upstream: tuple[int, ...],
) -> str:
    """Whether a thread about to wait for the execution lock would be waiting for ITSELF.

    (#28, pure — pinned) THE CYCLE, measured 2026-09-27: `evaluate_mutant` holds the lock for
    the whole evaluation and joins the worker running a test; when that test runs the engine
    in-process, the worker's nested acquire waits on the holder while the holder waits on the
    worker. Only the holder's timeout breaks it, by abandoning a worker parked in C where the
    injection cannot land — so the worker dies the instant its acquire finally succeeds, OWNING
    the lock, and every later evaluation is refused `orphaned`. `execution_lock_disposition`
    DETECTS that afterwards; this decides it BEFORE the wait, where refusing costs nothing.

    THREE states, three different actions:

      reentrant          -- the caller already owns it. The RLock admits the re-entry at once
                            (every patch site under `evaluate_mutant`, and the isolated worker's
                            hookwrapper, take this road); there is nothing to decide.
      nested_measurement -- the owner is UPSTREAM on the start/join edge: it started (a thread
                            that started) the caller and is waiting, in a bounded join, for the
                            caller to finish. Waiting completes the cycle. Refuse instead.
      acquire            -- no cycle the edge can show: the lock is free, or held by a thread whose
                            release does not wait on this one. Contend under the existing bounds;
                            serialising unrelated threads is exactly what the lock is for.

    ``owner_tid`` is the ownership record and ``repr_owner`` the lock repr's owner, the same two
    channels `execution_lock_disposition` reads (the record is blind in the window between
    `acquire()` returning and the record being written); 0 means "none recorded" and is never
    matched as a thread. ``upstream`` is `interrupt.starter_chain()` — the live threads waiting on
    the caller, nearest first. Supplied by the caller, so this is a total function over literals
    rather than a snapshot of a race.
    """
    known = tuple(tid for tid in (owner_tid, repr_owner) if tid)
    if self_tid in known:
        return "reentrant"
    if any(tid in upstream for tid in known):
        return "nested_measurement"
    return "acquire"


def _lock_owner_from_repr() -> int:
    """The execution lock's true owner, read from CPython's own repr. 0 if unreadable.

    The THIRD orphan channel, and the only one that saw the dead owner in the measured case:
    the record was 0 (the thread died before it could be written) and two threads were alive, so
    sole-survivor stayed silent. `repr` named it correctly in every sample of every run.

    Not a documented contract, which is exactly why `test_rlock_repr_still_names_its_owner`
    constructs a genuinely held lock and asserts this reads its id back. A CPython format change
    then fails LOUDLY in the suite rather than silently degrading detection to the other two.
    """
    try:
        return parse_lock_owner(repr(_EXECUTION_LOCK))
    # BLE001: a probe that cannot read must abstain, never break the acquire it is informing
    except Exception:  # noqa: BLE001
        return 0


def _note_lock_entry() -> None:
    """Record this thread as owner. Called with the lock ALREADY HELD."""
    global _LOCK_OWNER_TID, _LOCK_DEPTH
    _LOCK_OWNER_TID = threading.get_ident()
    _LOCK_DEPTH += 1


def _note_lock_exit() -> None:
    """Drop one level of ownership. Called with the lock STILL HELD, so this cannot race."""
    global _LOCK_OWNER_TID, _LOCK_DEPTH
    _LOCK_DEPTH = max(0, _LOCK_DEPTH - 1)
    if _LOCK_DEPTH == 0:
        _LOCK_OWNER_TID = 0


def _live_thread_ids() -> tuple[int, ...]:
    """Ids of threads that currently exist.

    `threading.enumerate()` rather than `sys._current_frames()`: it is the public API, and a
    thread killed by an async exception still runs `_bootstrap_inner`'s cleanup, so it leaves
    this set. That departure is exactly what makes an orphaned owner detectable.
    """
    return tuple(t.ident for t in threading.enumerate() if t.ident is not None)


def _acquire_execution_lock(
    probe_s: float = _LOCK_PROBE_S, wait_s: float = _LOCK_WAIT_S
) -> None:
    """Take the execution lock under a bound, or REFUSE with a named reason.

    Probe, then classify, then wait -- rather than one long timeout -- because the two failing
    states differ in whether waiting can possibly help. An orphaned lock is refused at the probe:
    a longer bound would only lengthen a hang whose outcome is already determined.

    A nested caller passes `_NESTED_GUARD_S` instead, because it is answering a different question
    -- see that constant. Deriving its bound from the caller's own test budget looked principled
    and was merely related; the two measure different things, and the mismatch cost ~160x on a
    dogfood target before it was measured.

    THE WINDOW AFTER THE ACQUIRE, now closed (W#29). An async exception delivered as `acquire()`
    returns -- at that call's own eval-breaker check -- used to leave the lock held with no
    record, and this docstring called that window unclosable from Python. It is closable: the
    acquire is `acquire_unstranded`, whose handler sees the recursion depth rise and gives the lock
    back, and every caller records entry inside the `try` that releases. That window is where the
    measured defect landed. `execution_lock_disposition` still reads all three channels, because a
    lock stranded some other way (a second injection, or code under test) remains possible. #28
    also closes the ROUTE the measured case took: a worker whose own measurement holds the lock is
    refused by `_refuse_nested_measurement` before it can wait at all.
    """
    _refuse_nested_measurement()
    if acquire_unstranded(_EXECUTION_LOCK, timeout=probe_s):
        return
    _self = threading.get_ident()
    disposition = execution_lock_disposition(
        False, _LOCK_OWNER_TID, _lock_owner_from_repr(), _self, _live_thread_ids()
    )
    if disposition == "orphaned":
        raise ExecutionLockUnavailable(
            disposition, _LOCK_OWNER_TID or _lock_owner_from_repr()
        )
    if acquire_unstranded(_EXECUTION_LOCK, timeout=wait_s):
        return
    raise ExecutionLockUnavailable(
        execution_lock_disposition(
            False, _LOCK_OWNER_TID, _lock_owner_from_repr(), _self, _live_thread_ids()
        ),
        _LOCK_OWNER_TID or _lock_owner_from_repr(),
    )


def _refuse_nested_measurement() -> None:
    """Raise `MeasurementRefused` when waiting for the lock would be waiting for an upstream joiner.

    (#28) Called BEFORE every blocking acquire — `_acquire_execution_lock` (so `_serialized` and
    the bounded `_execution_guard`) and the unbounded `_execution_guard` — so the refused thread
    never enters the C-level wait that injection cannot reach, and no orphan can be created. The
    decision is `nested_acquire_disposition`; this only gathers its inputs and acts on its answer.

    The refusal is RECORDED (`interrupt.mark_refusal`) before it is raised, on every measurement
    worker between this thread and the owner: pytest's call wrapper and `_run_test_with_timeout`'s
    own worker catch `BaseException`, and the nested engine may catch anything, so the exception is
    only how the nested engine unwinds — the record is how the measurement learns what happened.

    Costs one `isinstance` on any thread that is not a `JoinedWorker`, which is every top-level
    caller: the main thread evaluating mutants never reads the repr.
    """
    upstream = starter_chain()
    if not upstream:
        return
    record = _LOCK_OWNER_TID
    repr_owner = _lock_owner_from_repr()
    if (
        nested_acquire_disposition(record, repr_owner, threading.get_ident(), upstream)
        != "nested_measurement"
    ):
        return
    owner = record if record in upstream else repr_owner
    mark_refusal("nested_measurement", owner)
    raise MeasurementRefused("nested_measurement", owner)


def _serialized(fn):
    """Serialize a function that mutates process-global interpreter state.

    Applied rather than inlined because the region to protect is the WHOLE evaluation -- compile,
    install, run, restore -- and re-indenting 280 lines to wrap them in a `with` is a large
    diff whose risk is entirely unrelated to the defect.

    The acquire is BOUNDED (`_acquire_execution_lock`) rather than a bare `with`. Serialization is
    unchanged; what changed is that failing to get in is now a named fact instead of silence.
    Entry is recorded INSIDE the `try` that releases (W#29): recorded outside it, an injection
    landing at `_note_lock_entry`'s first instruction would leave the lock held by a thread that
    unwinds without releasing it.
    """

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        _acquire_execution_lock()
        try:
            _note_lock_entry()
            try:
                return fn(*args, **kwargs)
            finally:
                _note_lock_exit()
        finally:
            _EXECUTION_LOCK.release()

    return _wrapped


def _definition_file(original_func: Any) -> str | None:
    """The file the target's code was DEFINED in (#18): the plain function's, found through any wrapper.

    A decorator's wrapper (`functools.lru_cache`, `functools.wraps`) is what a module attribute holds,
    and it has no ``__code__`` of its own or carries the decorator's file. Reading the file off it left
    the line ledger intersecting the trace with the empty string (every body line "uncovered", measured
    on an `lru_cache` target) and the module-qualified patch without a source path. ``None`` when no
    code is reachable: absent, never an invented path.
    """
    plain = _unwrapped_original(original_func)
    code = getattr(plain if plain is not None else original_func, "__code__", None)
    return getattr(code, "co_filename", None)


def _prepare_base_globals(original_func: Callable[..., Any] | None) -> dict[str, Any]:
    """Copy current globals and their authoritative package metadata (#42/#46).

    Same-size rebindings invalidate a snapshot. Copy for each evaluation rather than
    guessing a package or treating dictionary length as an execution-context identity.
    """
    plain = _unwrapped_original(original_func)
    source = plain if plain is not None else original_func
    return dict(getattr(source, "__globals__", None) or {})


_KILL_REASONS = ("assertion", "exception", "crash")


def stronger_kill_reason(held: str | None, new: str) -> str:
    """The stronger of two kill reasons one test earned (Detective #145, pure — pinned).

    VALUE-SPECIFICATION PRECEDENCE: an assertion pins the return value, an exception is a declared
    failure of the same strength, a crash only proves the run differed. ``held`` is what the test was
    already credited (None when nothing), ``new`` a later reason for the same test id; the stronger
    stands, and a reason outside the vocabulary never displaces one inside it.
    """
    order = {reason: rank for rank, reason in enumerate(_KILL_REASONS)}
    if new not in order:
        return held if held is not None else new
    if held is None or held not in order:
        return new
    return held if order[held] <= order[new] else new


def value_search_standing(killed_by: str | None) -> str:
    """Whether one mutant's search for a VALUE killer is over (B-classes, ruling 7, pure — pinned).

    A crash kill shows the run differed, not what the mutant computes, so it never ends the search.
    It did: a crash-killed seed mutant never entered the widen, and a crash kill in the widen pruned
    the mutant, so a test that pinned its value never ran against it. P0 grounding measured a STATE
    mutant whose kill kind flipped crash <-> assertion with test order.

      "settled"  an assertion or exception kill: a test stated the value, and no later test can do more
      "open"     any other kill (a crash): recorded, and every remaining and widened test still runs
      "no_kill"  not a kill: the mutant's obligation is its survivor or refusal state's, not this one's
    """
    if killed_by in ("assertion", "exception"):
        return "settled"
    if killed_by in _KILL_REASONS:
        return "open"
    return "no_kill"


def _ran_test_ids(scoped: list[Callable[..., None]], result: MutantResult) -> set[str]:
    """The ids of the tests that STARTED against ``result``'s mutant (ruling 7's search record).

    ``tests_run`` is a prefix count of ``scoped`` (#18); an allowance that ended the scan early leaves
    the rest unrun, so they stay open to the widen rather than being recorded as searched. -1 (not
    recorded, the isolated path) reads as the whole scope.
    """
    from Wesker.ci import callable_test_id

    ran = scoped[: result.tests_run] if result.tests_run >= 0 else scoped
    return {callable_test_id(t) for t in ran}


def _upgrade_killed_record(records: list[dict], mutant_id: str, result: Any) -> None:
    """Re-credit a crash-killed mutant's record to the value kill a later test made (ruling 7)."""
    for record in records:
        if record.get("mutant_id") == mutant_id:
            record["killed_by"] = result.killed_by
            record["test"] = result.test_name


def killer_scan_standing(tests_total: int, tests_scanned: int, unresolved: int) -> str:
    """What one mutant's full-matrix scan covered (Detective #145, pure — pinned).

      "complete"    every test in its scope ran against it and every cell is a kill or a pass.
      "cut"         its allowance ran out before every test ran: the unrun cells are unknown.
      "unresolved"  every test ran, but some cell is neither a kill nor a pass (a loop budget, a wall
                    bound, a refused measurement), so the row may be missing a killer.

    A test the ORIGINAL also fails on is not unresolved: it is determinately no killer.
    """
    if tests_scanned < tests_total:
        return "cut"
    if unresolved > 0:
        return "unresolved"
    return "complete"


def note_scan_cell(
    reasons: dict[str, str],
    unresolved: list[str],
    test_id: str,
    outcome: str | None,
    refused: bool,
) -> None:
    """Record one test's cell of a mutant's scan (Detective #145).

    ``outcome`` is what the test did against the mutant after the original control: a kill reason, None
    (it passed, or the original reproduced its failure: determinately no killer), or an unresolved
    outcome. ``refused`` is True when the measurement itself was refused (a nested measurement, a
    prevented write), which `outcome` no longer shows.
    """
    if refused or outcome in ("diverged", "undetermined", "timeout"):
        unresolved.append(test_id)
    elif outcome in _KILL_REASONS:
        reasons[test_id] = stronger_kill_reason(reasons.get(test_id), outcome)


def kill_relation_standing(
    requested: bool,
    run_cut: bool,
    killed_mutants: int,
    mutants_with_row: int,
    incomplete_scans: int,
) -> str:
    """Whether a profile's per-test kill relation may be claimed, and if not, why (Detective #145,
    pure — pinned).

      "not_requested"    the full-matrix scan was not asked for: there is NO relation, and an empty
                         one must not be read as "no test kills anything".
      "run_cut"          the run stopped short (budget, memory, an uncontained worker): mutants after
                         the cut were never scanned.
      "scan_incomplete"  some killed mutant's scan did not cover every test or left a cell unresolved
                         (a loop budget, a wall bound, a refused measurement).
      "row_missing"      a killed mutant has no killer in its row (a kill that no scanned test
                         reproduces, e.g. a failure outside every test's call phase).
      "complete"         every scored killed mutant has a row and every scan covered its scope.

    A mutant with no verdict (diverged, undetermined, refused, original_also_fails, not_entered) is
    not killed and contributes no row; it is named by the profile's unscored records as before.
    """
    if not requested:
        return "not_requested"
    if run_cut:
        return "run_cut"
    if incomplete_scans > 0:
        return "scan_incomplete"
    if mutants_with_row < killed_mutants:
        return "row_missing"
    return "complete"


def first_refusal(
    refusal: str, refused_test: str | None, code: str, test_id: str
) -> tuple[str, str | None]:
    """The refusal an evaluation reports: the FIRST test refused keeps its name (#55, pure — pinned).

    A refused or voided test (nested measurement, prevented write, a failure the original reproduces)
    is named once, by the first test it happened to, and a later one never overwrites it. Split out of
    ``evaluate_mutant``'s loop, whose nesting the decision had pushed past what a reader holds: the loop
    only chooses WHEN a test is refused and which id it has; this only keeps the first.
    """
    if refused_test is not None:
        return refusal, refused_test
    return code, test_id


def _cap_bytes(megabytes: int | None) -> int | None:
    """``megabytes`` as bytes for :func:`~Wesker.memory_guard.bounded_address_space`; None is no cap."""
    return megabytes * 1024 * 1024 if megabytes else None


def memory_cut_run_standing(
    failed_with_memory_error: bool, raised_memory_error: bool
) -> str:
    """Whether the address-space cap stopped an in-process run of a mutant (W#29, pure — pinned).

    The in-process counterpart of ``_isolated_worker.memory_cut_standing`` (a test holds the two equal
    over every input; this one cannot import it, because a pin is a function of its arguments alone and
    that module is not loaded for an in-process run until a cap lands), with the same three answers
    (``cap_failed_node`` / ``cap_swallowed`` / ``no_cap``), because the two modes must give one mutant one
    verdict: a ``MemoryError`` the code under test catches (``except Exception: return -1``) leaves a test
    that fails on the VALUE the handler returned, and reading that as a kill lets the budget manufacture
    one. Either cap answer means the run is the budget's, not the suite's.
    """
    if failed_with_memory_error:
        return "cap_failed_node"
    return "cap_swallowed" if raised_memory_error else "no_cap"


class _MemoryWatch:
    """Record whether a ``MemoryError`` was raised while an in-process cap was in force (W#29).

    The isolated worker's own watch (``sys.monitoring`` RAISE under a tool id of its own) when the cap
    landed, and nothing when it did not: without a cap a ``MemoryError`` is the machine's, not ours.
    """

    def __init__(self, armed: bool) -> None:
        self.hit = False
        self._watch: Any = None
        if armed:
            from Wesker._isolated_worker import _MemoryErrorWatch

            self._watch = _MemoryErrorWatch()

    def __enter__(self) -> Self:
        if self._watch is not None:
            self._watch.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._watch is not None:
            self._watch.__exit__(*exc)
            self.hit = bool(self._watch.hit)


@_serialized
def evaluate_mutant(
    mutant: Mutant,
    test_functions: list[Callable[..., None]],
    # Optional in fact: the namespace seed below is `getattr(original_func, "__globals__",
    # None) or {}`, which is documented to degrade to an empty namespace when no original is
    # supplied. `run_function_profiling` passes whatever its own caller had, including None.
    original_func: Callable[..., Any] | None,
    timeout_ms: float = 5000,
    qualname: str | None = None,
    record_all_killers: bool = False,
    source_path: str | None = None,
    step_plan: StepPlan | None = None,
    liveness_ceiling_ms: float | None = None,
    address_cap_mb: int | None = None,
) -> MutantResult:
    """Evaluate a mutant against test functions.

    ``address_cap_mb`` bounds how far this process may GROW while a test runs the mutant (W#29): an
    allocation past it raises ``MemoryError``, and a mutant that does so, caught or not, is the unscored
    ``memory_cut`` outcome the isolated worker's cap produces — one mutant without a verdict. ``None``
    takes the run's memory budget (:func:`~Wesker.memory_guard.inprocess_cap_mb`); a platform that will
    not take the limit runs the mutant uncapped, as before.

    With a ``step_plan`` (W#27), each test's ORIGINAL loop count is measured once per pass before
    the mutant is installed, and every mutant observation of a test the original passed under the
    count is bounded at ``step_cap(count, factor, floor)`` iterations; exceeding it is the named
    non-kill ``diverged``. Without one, observations are bounded by the wall clock alone.

    Compiles the mutated function, then monkey-patches it into each test's
    module namespace before invoking the test with zero args (standard pytest
    contract). The original function is restored after each test.

    Kill attribution follows VALUE-SPECIFICATION PRECEDENCE (crash-as-spec): an
    *assertion* kill pins the return value, so it is the strongest verdict and
    ends the search immediately. A crash kill establishes a different execution
    without pinning the value; an expired wall or step bound remains unresolved.
    Search keeps going for a later assertion kill and retains the weaker outcome
    only when the covering tests are exhausted. This makes ``killed_by`` independent
    of test order: a mutant that
    ANY test kills by assertion is recorded value-killed, never a crash-survivor.

    With ``record_all_killers=True`` (full-matrix mode) every test is run and
    ``killed_by_tests`` records *all* killers; ``killed_by`` is ``"assertion"``
    when any killer pinned the value, else the first reason. Full-matrix mode
    shares ``timeout_ms`` across the whole test set, so callers must budget it
    for the full suite.

    ``liveness_ceiling_ms`` is the caller's remaining AGGREGATE deadline. A step-budgeted
    observation's wall is widened up to it (:func:`~Wesker.monitoring.armed_wall_ms`) so the wall
    can never decide what the budget decides; without a ceiling no wall is widened.
    """
    start = time.monotonic()
    # The mutant's shared allowance runs on its own clock (W#27). Time that is not the mutant's to
    # spend moves it forward: the original's counted run, and every step-budgeted observation, which
    # its own count and widened liveness wall bound instead.
    allowance_t0 = start

    # The module-qualified patch (module-level bindings AND class-method owners) needs the ABSOLUTE
    # source path to match call-site objects by co_filename. Callers pass qualname but not source_path,
    # so derive it from the original function's own code object — authoritative and absolute. Without
    # this the whole module-qualified patch was inert, so a method exercised via a factory whose class
    # is not imported into the test namespace (e.g. make_role_frame(...).relationP()) was a false survivor.
    if source_path is None:
        source_path = _definition_file(original_func)

    # Compile the mutated function — or, for a μ⁻ Form-B wrapper mutant, BUILD it by wrapping the
    # original at runtime (its mutated_node is a synthetic marker that is never compiled).
    try:
        if mutant.wrapper_factory is not None:
            # Form B: the codomain is delivered otherwise than by the return value (a generator's
            # yields), so the perturbation is a runtime wrapper, not an AST rewrite. func_name comes
            # from the ORIGINAL so the patch rebinds the same name the tests call; a missing original
            # leaves mutated_obj None and the constructed=False guard below routes it to
            # harness_error, exactly as an un-built AST mutant does.
            func_name = getattr(mutant.original_node, "name", None) or getattr(
                original_func, "__name__", None
            )
            mutated_obj = (
                _entry_probe(mutant.wrapper_factory(original_func))
                if original_func is not None
                else None
            )
            # A runtime wrapper adds no loop of its own; its body is the original's, so there is no
            # mutant code for a loop budget to count (W#27) — the wall clock bounds it.
            mutant_codes: tuple[types.CodeType, ...] = ()
        else:
            module_ast = _mutant_module(mutant.mutated_node)
            ast.fix_missing_locations(module_ast)
            code = compile(module_ast, "<mutant>", "exec")
            # Seed the mutant's namespace with the source module's globals so it can
            # resolve sibling helpers, module constants, and imports. Without this a
            # function that calls a module-level helper raises NameError under EVERY
            # mutant — a false all-crash 100% that hides whether the mutation's
            # behavior is actually caught. Degrades to an empty namespace (the prior
            # behavior) when the caller passes no original_func.
            namespace = _prepare_base_globals(original_func)
            # S102: intentional: compiling AST mutants
            exec(code, namespace)  # noqa: S102  # nosec B102
            func_name = getattr(mutant.mutated_node, "name", None)
            mutated_obj = namespace.get(func_name) if func_name else None
            # The code the mutant's loops live in, read BEFORE the entry probe wraps it (W#27).
            mutant_codes = (
                _step_codes_of(mutated_obj) if mutated_obj is not None else ()
            )
            if mutated_obj is not None:
                # Make ENTERING the mutant observable, not just installing it (#18). Wrapped here,
                # at the single point the object is built, so every install path downstream —
                # `_patch_mutant_into_test`'s four strategies and `_patch_module_qualified`'s
                # module/owner loops — carries the same recorder without knowing about it.
                mutated_obj = _entry_probe(mutated_obj)
        # `func_name is None` is already implied (the lookup above yields None without it), but
        # saying it here is what narrows the name for the patch/restore code below — where an
        # unrestored binding would leak this mutant into the NEXT one's evaluation.
        if mutated_obj is None or func_name is None:
            # The mutant was never BUILT — the compiled module has no such name. That is a
            # fact about this engine, not about the user's tests, and it used to return
            # `killed=True, killed_by="crash"`: a harness failure counted straight into the
            # adequacy numerator, indistinguishable from a suite that caught something (#18).
            # `constructed=False` routes it to `harness_error`, outside the denominator.
            # The enclosing loop already takes this direction when `evaluate_mutant` itself
            # raises ("un-evaluable survivor — conservative, never inflates the kill score");
            # these two returns were the one place that inflated it.
            return MutantResult(
                mutant=mutant,
                killed=False,
                constructed=False,
                elapsed_ms=_elapsed(start),
            )
    # BLE001: compiling and executing the mutated definition runs its decorators and
    # defaults (arbitrary user code); any failure means no mutant was constructed
    except Exception:  # noqa: BLE001
        # Compile/exec of the mutated AST failed. Same category as above: no mutant exists,
        # so no test can have detected one.
        return MutantResult(
            mutant=mutant,
            killed=False,
            constructed=False,
            elapsed_ms=_elapsed(start),
        )

    # Patch module-qualified bindings (pkg.func / mi.func) to the mutant for the
    # whole evaluation, so tests that call through the module namespace exercise
    # the mutant — not only tests that call a bare imported name. Restored in the
    # finally regardless of how the loop exits. No-op when source_path is absent,
    # so existing callers/output are unchanged.
    # W#27: the ORIGINAL's loop count on a test sets that test's budget. It is measured lazily, the
    # first time a test is about to observe a mutant this pass (`_measure_original_step_in_place`),
    # so a test the first-kill short-circuit never reaches is never run for it.
    original_codes = _step_codes_of(original_func) if original_func is not None else ()
    budgeted = step_plan is not None and bool(mutant_codes) and bool(original_codes)

    # `@_serialized` holds the execution lock for this whole call, so one proof covers the entire
    # patch/run/restore phase below. The decorator owns EXCLUSION; the proof owns the type-level
    # evidence that a patch site was reached with it held (#19).
    _proof = _held_patch_proof()
    module_saved = _patch_module_qualified(
        _proof,
        func_name,
        mutated_obj,
        source_path,
        qualname,
    )
    try:
        # Run tests against mutated function
        # Full-matrix scan (record_all_killers): each test's own cell, kept apart from the verdict below.
        # The verdict follows the same state machine with the scan on or off (`decided` freezes it at
        # the first value kill instead of returning), so the scan only ADDS the relation.
        scan_reasons: dict[str, str] = {}
        scan_unresolved: list[str] = []
        decided: dict[str, Any] | None = None
        first_reason: str | None = None  # provisional crash kill (no assertion yet)
        first_killer: str | None = None
        saw_uncontained = False  # a timed-out worker that could not be stopped (#14)
        uncontained_test: str | None = None  # the first test whose worker that was
        if step_plan is not None and step_plan.uncontained_test is not None:
            # An ORIGINAL counted run left a live worker behind (W#27): every observation in this
            # process after it shares an interpreter with a runaway, so none of them is contained.
            saw_uncontained = True
            uncontained_test = step_plan.uncontained_test
        # A test whose nested measurement was refused (#28): it runs the engine, so inside this
        # held evaluation it could not be measured at all. Remembered so a mutant nothing else
        # kills is NAMED rather than read as a survivor; a kill another test earns outranks it.
        refusal = ""
        refused_test: str | None = None
        # What a `write_outside_authority` refusal prevented (Detective #105), for the refused test.
        refused_writes: list[str] = []
        # How many tests actually got to run against this mutant. `entered` is only
        # INTERPRETABLE when at least one did: with an empty scoped set — which is the normal
        # state of Detective's synthesis path, where the tests do not exist yet — the probe is
        # never called, and reading that `False` as "installed but bypassed" routes every
        # mutant to `not_entered`, empties the denominator, and reports a function with no
        # tests at all as fully specified. A false COMPLETE is the one outcome this engine
        # must never produce, so with `ran == 0` entry stays UNOBSERVED (None) and the mutant
        # is scored a plain survivor, exactly as before #18.
        ran = 0
        # Install sites seen so far (#50): tests whose namespace took the mutant, and every test tried.
        patched_tests = 0
        refused_tests = 0
        tried: list[Callable[..., None]] = []

        def _installed_now() -> bool:
            """False only when a binding was REFUSED and nothing took the mutant, as of now (#50)."""
            injected = (
                0
                if module_saved
                or patched_tests
                or not (refused_tests or module_saved.refused)
                else sum(1 for t in tried if _test_call_args(t, mutated_obj))
            )
            return (
                install_standing(
                    ran,
                    len(module_saved),
                    patched_tests,
                    injected,
                    refused_tests + module_saved.refused,
                )
                != "not_installed"
            )

        for test_fn in test_functions:
            remaining_ms = timeout_ms - _elapsed(allowance_t0)
            if remaining_ms <= 0:
                if decided is not None:
                    break  # budget hit after the verdict — keep the cells already collected
                if first_reason is not None and first_reason not in (
                    "undetermined",
                    "timeout",
                ):
                    break  # already have a kill; settle for it below
                return MutantResult(
                    mutant=mutant,
                    killed=False,
                    killed_by="undetermined",
                    contained=not saw_uncontained,
                    uncontained_test=uncontained_test,
                    entered=(getattr(mutated_obj, "entered", None) if ran else None),
                    installed=_installed_now(),
                    tests_run=ran,
                    elapsed_ms=_elapsed(start),
                )
            if step_plan is not None and budgeted:
                # The original's counted run of THIS test, once per pass, before the mutant is
                # patched into the test's namespace. Its time is not the mutant's to spend.
                spent_ms = _measure_original_step_in_place(
                    step_plan,
                    test_fn,
                    original_func,
                    original_codes,
                    module_saved,
                    func_name,
                    _original_count_wall_ms(timeout_ms),
                )
                allowance_t0 += spent_ms / 1000.0
                remaining_ms = timeout_ms - _elapsed(allowance_t0)
                if step_plan.uncontained_test is not None and not saw_uncontained:
                    saw_uncontained = True
                    uncontained_test = step_plan.uncontained_test
            # Strategy: monkey-patch the mutated function into the test's namespace
            # so the test calls the mutant instead of the original. Uses __globals__
            # (the test function's defining module globals) which works reliably for
            # both regular imports and dynamically loaded test modules. Falls back to
            # inspect.getmodule for inline test callables without __globals__.
            patch_name = qualname or func_name
            patched, saved, patch_target, refused = _patch_mutant_into_test_ex(
                _proof, test_fn, patch_name, mutated_obj
            )
            ran += 1
            tried.append(test_fn)
            if patched:
                patched_tests += 1
            if refused:
                refused_tests += 1
            try:
                arm_codes: tuple[types.CodeType, ...] = ()
                arm_cap: int | None = None
                original_state, original_count = "unmeasured", 0
                test_wall_ms = remaining_ms
                if step_plan is not None and budgeted:
                    from Wesker.ci import callable_test_id
                    from Wesker.monitoring import armed_wall_ms, mutant_step_cap

                    test_key = callable_test_id(test_fn)
                    original_state, original_count = step_plan.originals.get(
                        test_key, ("unmeasured", 0)
                    )
                    cap_code, cap = mutant_step_cap(
                        original_state,
                        original_count,
                        step_plan.factor,
                        step_plan.floor,
                    )
                    if cap_code == "armed" and cap is not None:
                        arm_codes = mutant_codes
                        if step_plan.enforce:
                            arm_cap = cap
                            # The wall bounds liveness only: widen it to what reaching the cap
                            # costs, inside the aggregate deadline, so it cannot decide first.
                            test_wall_ms = armed_wall_ms(
                                cap,
                                step_plan.original_ms.get(test_key, 0.0),
                                remaining_ms,
                                None
                                if liveness_ceiling_ms is None
                                else liveness_ceiling_ms - _elapsed(start),
                            )
                step_sink: list[int] = []
                # Only an armed observation carries the budget arguments, so an unbudgeted run
                # makes exactly the call it always made.
                step_args: dict[str, Any] = (
                    {
                        "step_codes": arm_codes,
                        "step_cap": arm_cap,
                        "step_sink": step_sink,
                    }
                    if arm_codes
                    else {}
                )
                observed_t0 = time.monotonic()
                # Armed for exactly the run that executes the mutant (Detective #105): the working
                # directory is the project root, so a mutated path lands there unless the write is
                # prevented. The window's record, not the test's outcome, says whether one was: the
                # run's failure — or its pass, if the target swallowed the guard — is the guard's.
                # The original-control below runs the ORIGINAL with every installed binding restored,
                # so it stays unarmed, like the baseline.
                # A test boundary (#49): a Form B wrapper's memory (stale) ends with the test that made it.
                begin_test()
                # The cap is entered BEFORE the write guard (which refuses a `setrlimit` made inside its
                # own window) and its watch only when the cap actually landed.
                with (
                    bounded_address_space(
                        _cap_bytes(inprocess_cap_mb(address_cap_mb))
                    ) as capped,
                    _MemoryWatch(capped) as memory_watch,
                    contain_writes() as blocked,
                ):
                    result = _run_test_with_timeout(
                        test_fn,
                        _unwrap_descriptor(mutated_obj),
                        patched,
                        test_wall_ms,
                        **step_args,
                    )
                if (
                    capped
                    and result != "uncontained"
                    # A test that fails with the MemoryError reads "crash"; the watch, which sees the
                    # error raised wherever it is caught, is the evidence that it was the cap's.
                    and memory_cut_run_standing(
                        result == "crash" and memory_watch.hit, memory_watch.hit
                    )
                    != "no_cap"
                ):
                    # The cap stopped this mutant, caught or not (W#29): whatever the test made of the
                    # error is the budget's, never a kill and never a pass. ONE mutant with no verdict.
                    # What it allocated is released before the next mutant runs, so that mutant's verdict
                    # is its own, not the runaway's.
                    _reclaim()
                    from Wesker.ci import callable_test_id

                    return MutantResult(
                        mutant=mutant,
                        killed=False,
                        killed_by=MEMORY_CUT,
                        test_name=callable_test_id(test_fn),
                        contained=not saw_uncontained,
                        uncontained_test=uncontained_test,
                        installed=patched,
                        tests_run=ran,
                        elapsed_ms=_elapsed(start),
                    )
                if blocked and result != "uncontained":
                    result = WRITE_OUTSIDE_AUTHORITY
                observed_ms = _elapsed(observed_t0)
                if arm_cap is not None:
                    # A budgeted observation took as long as THIS machine needs for its iterations.
                    # Charged to the shared allowance, a slower core would starve the tests after
                    # it — a later kill read `diverged`, a survivor `undetermined` (measured under
                    # `taskpolicy -b`) — the wall deciding what the count decides (W#27).
                    allowance_t0 += observed_ms / 1000.0
                if step_plan is not None and step_plan.log_path and budgeted:
                    from Wesker.ci import callable_test_id

                    test_key = callable_test_id(test_fn)
                    _record_step_observation(
                        step_plan,
                        {
                            "source": source_path,
                            "qualname": qualname,
                            "mutant": getattr(mutant, "mutant_id", ""),
                            "category": getattr(
                                mutant.category, "value", str(mutant.category)
                            ),
                            "description": getattr(mutant, "description", ""),
                            "test": test_key,
                            "original": original_state,
                            "original_iterations": original_count,
                            "original_ms": round(
                                step_plan.original_ms.get(test_key, -1.0), 3
                            ),
                            "mutant_iterations": step_sink[0] if step_sink else None,
                            "mutant_ms": round(observed_ms, 3),
                            "wall_bound_ms": round(test_wall_ms, 3),
                            "result": result,
                        },
                    )
                if result == "uncontained":
                    # Timed out AND the worker could not be stopped. Measurement is uncontained (#14).
                    saw_uncontained = True
                    if uncontained_test is None:
                        from Wesker.ci import callable_test_id

                        uncontained_test = callable_test_id(test_fn)
                    result = "undetermined"
                refused_cell = result in ("nested_measurement", WRITE_OUTSIDE_AUTHORITY)
                if refused_cell:
                    # NOT A KILL REASON (#28): the test runs the engine and its nested measurement
                    # was refused before it could wait for the lock this evaluation holds. Whatever
                    # the test did after that — fail on the refusal, swallow it, pass — says nothing
                    # about this mutant, so it is neither a kill nor a pass. Kept by name; the loop
                    # goes on, because another test may still kill the mutant outright. A prevented
                    # write (#105) is the same kind of fact: the run never finished as the mutant
                    # would have run it.
                    if refused_test is None:
                        refused_writes = list(dict.fromkeys(blocked))[:3]
                    from Wesker.ci import callable_test_id

                    refusal, refused_test = first_refusal(
                        refusal, refused_test, result, callable_test_id(test_fn)
                    )
                    result = None
                # A failure is only a KILL if the mutation CAUSED it, and that is a DIFFERENCE FROM THE
                # ORIGINAL on the same input (KNOWABILITY Def. 2.3): re-run the test with the ORIGINAL
                # in place and read both outcomes through `original_control_standing`, the one
                # decision the isolated worker shares (#55). Two reasons it must run for every
                # failure, patched or not:
                #
                #  * UNPATCHED. The unpatched path INJECTS the mutant as a positional argument -- a
                #    contract only Wesker's own inline tests observe. A discovered test with an
                #    unfilled fixture parameter receives the mutant AS the fixture and fails on
                #    garbage; that failure is about the fixture, not the mutation.
                #    Measured on prism/economics.py::analyze: without this,
                #    test_nudge_contains_tool_count (another module; never references `analyze`; needs
                #    a `tmp_state` fixture) was credited with 118 of 131 "assertion kills" -- a 100%
                #    kill rate that was almost entirely this artifact.
                #  * PATCHED. A mutant that corrupts state a copy of the arguments cannot reach (a
                #    module global, a class attribute, a file) fails every test that reads it
                #    afterwards, and so does the original.
                #
                # Only on failure, so a passing suite pays nothing.
                if (
                    result in ("assertion", "exception", "crash")
                    and original_func is not None
                ):
                    control = _outcome_on_original(
                        test_fn,
                        original_func,
                        module_saved,
                        func_name,
                        max(timeout_ms - _elapsed(allowance_t0), 1.0),
                        binding=(
                            _proof,
                            patched,
                            saved,
                            patch_target,
                            patch_name,
                            mutated_obj,
                        ),
                    )
                    if original_control_standing(result, control) == "control_same":
                        # The original fails the same way here: this test detected nothing. Not a
                        # kill, and not a survivor either -- named, like a refused measurement; a kill
                        # another test earns still outranks it.
                        from Wesker.ci import callable_test_id

                        refusal, refused_test = first_refusal(
                            refusal,
                            refused_test,
                            ORIGINAL_ALSO_FAILS,
                            callable_test_id(test_fn),
                        )
                        result = None
                if result is not None:
                    # The kill vocabulary (issue #16). Coverage is keyed the same way in
                    # `trace_suite`, and a caller runs set-cover over BOTH — two vocabularies
                    # would intersect to nothing and report every mutant a covered test kills
                    # as an unpinned survivor. Root comes from `ci._PROJECT_ROOT`, not an
                    # argument, so the two sites cannot drift apart.
                    #
                    # Imported HERE, not at module scope: `ci` imports `run_function_converged`
                    # from this module at module scope, so the reverse edge can only ever be
                    # lazy. This branch runs on a KILL, not per test, and the cost after the
                    # first is a `sys.modules` lookup.
                    from Wesker.ci import callable_test_id

                    tname = callable_test_id(test_fn)
                    if decided is not None:
                        pass  # the verdict is settled; this test only adds its cell (below)
                    elif result in ("assertion", "exception"):
                        # Strongest verdict: the value is pinned — stop here. An exception
                        # kill is the same strength as an assertion: both are a test stating
                        # what the function does and the mutant contradicting it. Scanning on
                        # for a "better" kill would find none, and treating it as provisional
                        # would let a later crash-kill overwrite a real pin.
                        verdict: dict[str, Any] = {
                            "killed": True,
                            "killed_by": result,
                            "test_name": tname,
                            "entered": (
                                getattr(mutated_obj, "entered", None) if ran else None
                            ),
                            "tests_run": ran,
                        }
                        if not record_all_killers:
                            return MutantResult(
                                mutant=mutant,
                                contained=not saw_uncontained,
                                uncontained_test=uncontained_test,
                                installed=_installed_now(),
                                elapsed_ms=_elapsed(start),
                                **verdict,
                            )
                        decided = verdict
                    elif result == "crash":
                        first_reason, first_killer = result, tname
                    elif result == "diverged":
                        if first_reason is None or first_reason in (
                            "undetermined",
                            "timeout",
                        ):
                            first_reason, first_killer = result, tname
                    elif result in ("undetermined", "timeout") and first_reason is None:
                        first_reason, first_killer = "undetermined", tname
                if record_all_killers:
                    from Wesker.ci import callable_test_id

                    note_scan_cell(
                        scan_reasons,
                        scan_unresolved,
                        callable_test_id(test_fn),
                        result,
                        refused_cell,
                    )
            finally:
                _unpatch_mutant(_proof, patched, saved, patch_target, func_name)

        # The relation this evaluation measured, beside (never inside) the verdict below (Detective #145).
        scan: dict[str, Any] = (
            {
                "killed_by_tests": list(scan_reasons),
                "killer_reasons": dict(scan_reasons),
                "unresolved_tests": list(scan_unresolved),
                "killer_scan": killer_scan_standing(
                    len(test_functions), ran, len(scan_unresolved)
                ),
            }
            if record_all_killers
            else {}
        )
        if decided is not None:
            return MutantResult(
                mutant=mutant,
                contained=not saw_uncontained,
                uncontained_test=uncontained_test,
                installed=_installed_now(),
                elapsed_ms=_elapsed(start),
                **decided,
                **scan,
            )
        if first_reason is not None:
            # Deterministic SICP: crash kills count as kills; divergence and undetermined
            # timeouts are named non-kills (issue #27).
            is_kill = first_reason in ("assertion", "exception", "crash")
            return MutantResult(
                mutant=mutant,
                killed=is_kill,
                killed_by=first_reason,
                test_name=first_killer,
                contained=not saw_uncontained,
                uncontained_test=uncontained_test,
                entered=(getattr(mutated_obj, "entered", None) if ran else None),
                installed=_installed_now(),
                tests_run=ran,
                elapsed_ms=_elapsed(start),
                **scan,
            )
        # THE survivor return, and the one #18 exists for: "no test detected this" and "no test
        # ever called this" are the same silence here, and only `entered` tells them apart.
        return MutantResult(
            mutant=mutant,
            killed=False,
            # The plain-survivor return, and the ONE of the five that omitted this — so it took
            # the dataclass default `True` and reported a survivor as contained even when a
            # worker had outlived `abandon`. Reachable whenever an uncontained timeout is nulled
            # by the `_outcome_on_original` attribution control, i.e. the `patched is False`
            # path this function's own comment names as every parametrized test.
            contained=not saw_uncontained,
            uncontained_test=uncontained_test,
            entered=(getattr(mutated_obj, "entered", None) if ran else None),
            installed=_installed_now(),
            tests_run=ran,
            # Nothing killed it, but a test that might have was refused (#28): not a survivor.
            refusal=refusal,
            refused_test=refused_test,
            blocked_writes=refused_writes,
            elapsed_ms=_elapsed(start),
            **scan,
        )
    finally:
        for _mod, _orig in module_saved:
            try:
                setattr(_mod, func_name, _orig)
            # BLE001/S110: one binding that refuses restoration must not skip the rest or
            # mask the result being returned
            except Exception:  # noqa: BLE001, S110
                pass


#: The refusal (and so the unscored disposition) for a mutant whose only failing tests fail the same
#: way against the ORIGINAL in the same process state (#55): those tests detected nothing.
ORIGINAL_ALSO_FAILS = "original_also_fails"


def original_control_standing(
    mutant_outcome: str | None, control_outcome: str | None
) -> str:
    """Whether one test's failure under a mutant is a DIFFERENCE FROM THE ORIGINAL (#55, pure — pinned).

    KNOWABILITY Def. 2.3: a suite kills ``p∘f`` iff ``p(f(x)) != f(x)`` for some authored ``x``. A test
    that fails under the mutant is evidence only if the ORIGINAL, run against the same test in the same
    process state, does not fail the same way. The in-process loop re-ran the original for the tests it
    could not patch the mutant into; the isolated worker re-ran nothing, so a failure the original also
    produces was counted as a kill. Both modes now read this one decision. ``mutant_outcome`` and
    ``control_outcome`` are the run ladder's words (``assertion`` / ``exception`` / ``crash`` / an
    unresolved code), ``None`` for a pass.

      not_a_failure    the mutant's run was not a failure outcome: nothing to control.
      control_passed   the original passes: the failure is the mutation's. The kill stands.
      control_differs  the original fails, but not the same way (a crash where the mutant asserts, or the
                       reverse, or an unresolved bound): the runs differ, so the kill stands.
      control_same     the original fails the same way: the test detected nothing. NOT a kill -- the
                       caller names it ``original_also_fails`` (unscored), never a survivor.
    """
    if mutant_outcome not in ("assertion", "exception", "crash"):
        return "not_a_failure"
    if control_outcome is None:
        return "control_passed"
    if control_outcome == mutant_outcome:
        return "control_same"
    return "control_differs"


def _shared_arguments(test_functions: list[Callable[..., None]]) -> list[str]:
    """The test arguments no evaluation could be handed a fresh copy of, named (#55).

    Read off the `FreshArguments` that `pytest_runner._make_item_callable` and
    `pytest_discovery._bind_item` attach to each callable they build, AFTER the baseline has run, so an
    argument found identity-sensitive by that run is included. A callable built elsewhere (an inline or
    legacy test) has no parametrized arguments and carries none: nothing to name, which is not a claim
    that anything was copied.
    """
    named: set[str] = set()
    for test in test_functions:
        fresh = getattr(test, "__wesker_fresh_arguments__", None)
        if fresh is not None:
            named.update(fresh.shared())
    return sorted(named)


def _outcome_on_original(
    test_fn: Callable[..., None],
    original_func: Callable[..., Any],
    module_saved: list[tuple[Any, Any]],
    func_name: str | None,
    remaining_ms: float,
    binding: tuple[Any, ...] | None = None,
) -> str | None:
    """Re-run ``test_fn`` against the ORIGINAL and return its outcome — the attribution
    control for a test the mutant could not be patched INTO.

    The module-qualified bindings must be restored for this call, not merely the injected
    argument. Injection is a contract only Wesker's own inline tests observe; a DISCOVERED
    test calls through its module and ignores the injected value, so with ``module_saved``
    still installed both runs execute the MUTANT, agree trivially, and a real kill is
    discarded. That is not hypothetical: a parametrized case is bound through a wrapper
    whose ``__globals__`` carry no target binding, so ``patched`` is False for EVERY
    parametrized test — every kill they earn would be nullified, silently, in any suite
    that uses ``@pytest.mark.parametrize``.

    The live patched objects are captured and re-installed verbatim afterwards, which keeps
    the descriptor shape ``_patch_module_qualified`` built for class-method owners.
    """
    if func_name is None:
        # Without a name there is nothing to rebind, and the loop below would fail on every
        # target INSIDE its own `except: continue` — leaving the mutant installed and running
        # this control against itself. The two runs would then agree trivially and the caller
        # would discard a real kill, which is the exact artifact this function exists to
        # prevent. `None` cannot equal the caller's `result` (it checks `is not None` first),
        # so declining here preserves the kill rather than silently erasing it.
        return None
    # The mutant may ALSO be installed in the test's own namespace (`binding`, the arguments of the
    # `_patch_mutant_into_test` call that installed it). The control must see the original there too,
    # so that binding is lifted for the run and put back verbatim after (#55). It goes first: it was
    # installed AFTER the module-qualified bindings, so what it saved is already the module-patched
    # state, and the module restore below is what turns that into the original.
    lifted: Any = None
    proof: Any = None
    patch_target: Any = None
    if binding is not None and binding[1]:
        proof, _patched, saved_binding, patch_target = binding[:4]
        lifted = _read_patched_binding(patch_target, func_name)
        _unpatch_mutant(proof, True, saved_binding, patch_target, func_name)
    live: list[tuple[Any, Any]] = []
    for target, saved in module_saved:
        try:
            live.append((target, _get_raw_attr(target, func_name)))
            setattr(target, func_name, saved)
        # BLE001/S112: a target that cannot be read or rebound keeps its current binding
        except Exception:  # noqa: BLE001, S112
            continue
    try:
        return _run_test_with_timeout(
            test_fn, _unwrap_descriptor(original_func), False, remaining_ms
        )
    finally:
        for target, current in live:
            try:
                setattr(target, func_name, current)
            # BLE001/S110: re-installing one binding must not skip the rest
            except Exception:  # noqa: BLE001, S110
                pass
        if patch_target is not None:
            _unpatch_mutant(proof, True, lifted, patch_target, func_name)


def _read_patched_binding(patch_target: Any, func_name: str) -> Any:
    """What ``patch_target`` holds under ``func_name`` right now, in the shapes
    :func:`_unpatch_mutant` writes back (a namespace dict, a closure cell, an owner object)."""
    if isinstance(patch_target, dict):
        return patch_target.get(func_name)
    if (
        isinstance(patch_target, tuple)
        and len(patch_target) == 2
        and patch_target[0] == "closure_cell"
    ):
        return patch_target[1].cell_contents
    return _get_raw_attr(patch_target, func_name)


def _is_declared_failure(exc: BaseException) -> bool:
    """True for pytest's ``Failed`` — the outcome pytest raises when a test DECLARES a
    failure rather than blowing up: a violated ``pytest.raises(...)`` contract ("DID NOT
    RAISE"), or an explicit ``pytest.fail()``.

    It matters because ``Failed`` derives from ``BaseException``, NOT ``AssertionError``
    (MRO: Failed -> OutcomeException -> BaseException). So ``except AssertionError`` cannot
    see it and it lands in the BaseException fallback beside genuine crashes — a category
    error. A crash means the mutant blew up and no test said anything about its VALUE; a
    declared failure means a test stated a contract and the mutant broke it. The second
    pins behaviour; the first does not.

    Identified by its BASE, because ``Failed.__module__`` is the string ``"builtins"`` —
    pytest rewrites it so tracebacks read ``Failed`` rather than ``_pytest.outcomes.Failed``.
    Trusting that attribute silently matches nothing, which is worse than not checking:
    every raises-kill keeps its crash verdict and the classifier looks like it simply does
    not work. ``OutcomeException.__module__`` is NOT rewritten, so the base is the honest
    signal, and requiring it keeps an unrelated user class named ``Failed`` out.

    Deliberately narrow. ``Skipped`` shares the ``OutcomeException`` base and would match a
    base-only check, but a skip is not a failure and must not read as a kill — hence the
    exact name. ``Exit`` derives from ``Exception`` and never reaches here at all.

    Detected STRUCTURALLY, never by importing pytest: this engine is zero-dependency and
    pytest is an optional extra (``Wesker[pytest]``), so importing ``_pytest.outcomes`` here
    would make the engine unimportable for consumers who never opted in, in order to
    classify an exception they cannot raise. With pytest absent, no ``Failed`` exists and
    this correctly returns False for everything.
    """
    cls = type(exc)
    if cls.__name__ != "Failed":
        return False
    return any(
        base.__name__ == "OutcomeException" and base.__module__.startswith("_pytest")
        for base in cls.__mro__
    )


def _test_signature_view(fn: Any, follow_wrapped: bool) -> Any:
    """A binding-only view of a test callable, never executed and never mutated (#47).

    Peels bound methods, partials and callable instances down to the function whose
    parameters decide binding; with ``follow_wrapped`` it follows a ``functools.wraps`` chain
    to the ADVERTISED signature. A plain function becomes a copy without ``__annotations__``
    or ``__annotate__``, so binding never evaluates a deferred annotation (3.14).
    """
    import inspect
    from functools import partial

    # Explicit signature declarations already supply parameter metadata.
    if getattr(fn, "__signature__", None) is not None:
        return fn
    if isinstance(fn, types.MethodType):
        return types.MethodType(
            _test_signature_view(fn.__func__, follow_wrapped), fn.__self__
        )
    if follow_wrapped:
        unwrapped = inspect.unwrap(
            fn,
            stop=lambda candidate: (
                getattr(candidate, "__signature__", None) is not None
            ),
        )
        if unwrapped is not fn:
            return _test_signature_view(unwrapped, False)
    if isinstance(fn, types.FunctionType):
        # FunctionType supplies binding metadata without copying __annotations__
        # or __annotate__. Never execute this view or mutate the original function.
        view = types.FunctionType(
            fn.__code__,
            fn.__globals__,
            fn.__name__,
            fn.__defaults__,
            fn.__closure__,
        )
        view.__kwdefaults__ = fn.__kwdefaults__
        return view
    if isinstance(fn, partial):
        return partial(
            _test_signature_view(fn.func, follow_wrapped), *fn.args, **fn.keywords
        )
    if not inspect.isclass(fn):
        call = inspect.getattr_static(type(fn), "__call__", None)
        if isinstance(call, (types.FunctionType, staticmethod, classmethod)):
            return _test_signature_view(call.__get__(fn, type(fn)), follow_wrapped)
    return fn


def _test_call_args(test_fn: Callable[..., None], mutated_func: Any) -> tuple[Any, ...]:
    """Choose an injected or empty call without executing the test (#47).

    Honor a wrapper's advertised signature when its own signature also binds.
    Fixture-bound wrappers can change arity, so their own signature is the fallback.
    Uninspectable callables retain one injected attempt, never an execution retry.
    """
    import inspect
    import sys

    injected = (mutated_func,)
    signature_options: dict[str, Any] = {}
    if sys.version_info >= (3, 14):
        from annotationlib import Format

        # Binding needs parameter shape, not deferred annotation values or effects.
        signature_options["annotation_format"] = Format.STRING
    try:
        actual = inspect.signature(
            _test_signature_view(test_fn, False),
            follow_wrapped=False,
            **signature_options,
        )
    except (TypeError, ValueError):
        return injected
    try:
        advertised = inspect.signature(
            _test_signature_view(test_fn, True), **signature_options
        )
    except (TypeError, ValueError):
        advertised = actual
    for signature in (advertised, actual):
        for args in (injected, ()):
            try:
                actual.bind(*args)
                signature.bind(*args)
            except TypeError:
                continue
            return args
    raise TypeError("test accepts neither an injected function nor no arguments")


#: The least wall bound an ORIGINAL's counted run gets (W#27). The in-process mutant allowance is
#: calibrated for one mutant's tests and can be a few milliseconds; the original's counted run is a
#: different observation that must COMPLETE to be a basis, so it is never held to that allowance.
#: A test the original cannot finish inside this bound is `original_undetermined` and gets no
#: budget — the wall clock bounds its mutants exactly as before.
_ORIGINAL_COUNT_FLOOR_MS = 5000.0


@dataclass
class StepPlan:
    """One function profiling pass's deterministic loop budget (W#27).

    ``originals`` caches, per test id, what the ORIGINAL's counted run of that test established
    (:func:`~Wesker.monitoring.original_step_observation`) and its loop count — measured once per
    pass, the first time the test is about to observe a mutant, through the same worker the mutants
    run in (in-process: `_measure_original_step_in_place`, bindings restored for that run; isolated:
    `_isolated_step_caps`, in the parent). Every mutant observation of that test then gets
    ``step_cap(count, factor, floor)`` when the original passed under the count
    (:func:`~Wesker.monitoring.mutant_step_cap`), and no budget otherwise.

    ``enforce=False`` counts without bounding: the calibration instrument
    (``WESKER_STEP_CALIBRATION_LOG``), which observes how far TERMINATING mutants actually go so
    the factor and floor are chosen from data. A calibration run is a measurement of the
    instrument, not a policy-conforming profile; its verdicts are those of the unbudgeted engine.
    """

    factor: int
    floor: int
    enforce: bool = True
    log_path: str = ""
    originals: dict[str, tuple[str, int]] = field(default_factory=dict)
    #: The wall time each ORIGINAL counted run took, per test id (W#27): what reaching a cap costs
    #: on THIS machine, in THIS process, measured rather than assumed.
    original_ms: dict[str, float] = field(default_factory=dict)
    #: The first test whose ORIGINAL counted run could not be stopped, if any: an uncontained
    #: worker poisons every later observation, so the evaluation that met it reports it (#14).
    uncontained_test: str | None = None


def step_plan_from_env() -> StepPlan:
    """The plan a profiling pass runs under: enforcing, unless a calibration log is requested."""
    import os

    from Wesker.monitoring import STEP_BUDGET_FACTOR, STEP_BUDGET_FLOOR

    log_path = os.environ.get("WESKER_STEP_CALIBRATION_LOG", "").strip()
    return StepPlan(
        STEP_BUDGET_FACTOR,
        STEP_BUDGET_FLOOR,
        enforce=not log_path,
        log_path=log_path,
    )


def _step_codes_of(obj: Any) -> tuple[types.CodeType, ...]:
    """The code a loop budget counts for a callable (W#27): the innermost function's own code.

    Descriptors are peeled and ``__wrapped__`` chains followed (the entry probe and any
    ``functools.wraps`` decorator), so the count lands on the body the mutation lives in; the
    budget adds nested code (comprehensions, inner functions) itself. A callable with no Python
    code — a builtin, a C extension, a wrapper that hides its target — has none, and then no
    budget is armed: the wall clock bounds it as before.
    """
    import inspect

    fn = _unwrap_descriptor(obj)
    try:
        fn = inspect.unwrap(fn)
    # BLE001: a wrapper chain that cannot be followed (a cycle, a hostile __wrapped__) yields no
    # code to count, never a crash in the measurement
    except Exception:  # noqa: BLE001
        return ()
    code = getattr(fn, "__code__", None)
    return (code,) if isinstance(code, types.CodeType) else ()


def _measure_original_steps(
    plan: StepPlan,
    test_functions: list[Callable[..., None]],
    original_func: Any,
    original_codes: tuple[types.CodeType, ...],
    bound_ms: float,
) -> None:
    """Count the ORIGINAL's loop iterations on every test not yet measured this pass (W#27).

    The isolated path's counter: no mutant is installed in this process there, so the tests run
    against the original as they stand, through `_run_test_with_timeout` itself — the worker, the
    argument selection and the redirects a mutant observation gets — so the count and the cap
    compare like with like. Cached on the plan: each test is measured once per pass.
    """
    from Wesker.ci import callable_test_id
    from Wesker.monitoring import original_step_observation

    target = _unwrap_descriptor(original_func)
    for test_fn in test_functions:
        key = callable_test_id(test_fn)
        if key in plan.originals:
            continue
        sink: list[int] = []
        t0 = time.monotonic()
        outcome = _run_test_with_timeout(
            test_fn, target, False, bound_ms, step_codes=original_codes, step_sink=sink
        )
        plan.original_ms[key] = _elapsed(t0)
        if outcome == "uncontained" and plan.uncontained_test is None:
            plan.uncontained_test = key
        state = original_step_observation(
            "passed" if outcome is None else outcome, bool(sink)
        )
        plan.originals[key] = (state, sink[0] if sink else 0)


def _measure_original_step_in_place(
    plan: StepPlan,
    test_fn: Callable[..., None],
    original_func: Any,
    original_codes: tuple[types.CodeType, ...],
    module_saved: list[tuple[Any, Any]],
    func_name: str | None,
    bound_ms: float,
) -> float:
    """Count the ORIGINAL's loop iterations on one test, mid-evaluation; return the ms it took (W#27).

    Called the first time a test is about to observe a mutant this pass, so a test the first-kill
    short-circuit never reaches is never run for a count. The mutant is already installed on its
    module-qualified owners at that point, so — exactly as ``_outcome_on_original`` does — those
    bindings are restored for this one run and re-installed afterwards; the test's own namespace
    has not been patched yet. A test already counted this pass costs nothing.
    """
    from Wesker.ci import callable_test_id
    from Wesker.monitoring import original_step_observation

    key = callable_test_id(test_fn)
    if key in plan.originals:
        return 0.0
    live: list[tuple[Any, Any]] = []
    if func_name is not None:
        for target, saved in module_saved:
            try:
                live.append((target, _get_raw_attr(target, func_name)))
                setattr(target, func_name, saved)
            # BLE001/S112: a target that cannot be read or rebound keeps its current binding
            except Exception:  # noqa: BLE001, S112
                continue
    t0 = time.monotonic()
    sink: list[int] = []
    try:
        outcome = _run_test_with_timeout(
            test_fn,
            _unwrap_descriptor(original_func),
            False,
            bound_ms,
            step_codes=original_codes,
            step_sink=sink,
        )
    finally:
        for target, current in live:
            try:
                setattr(target, func_name, current)
            # BLE001/S110: re-installing one binding must not skip the rest
            except Exception:  # noqa: BLE001, S110
                pass
    spent = _elapsed(t0)
    plan.original_ms[key] = spent
    if outcome == "uncontained" and plan.uncontained_test is None:
        plan.uncontained_test = key
    plan.originals[key] = (
        original_step_observation("passed" if outcome is None else outcome, bool(sink)),
        sink[0] if sink else 0,
    )
    return spent


def _record_step_observation(plan: StepPlan, row: dict[str, Any]) -> None:
    """Append one calibration observation as a JSON line (W#27). Never fails the run."""
    if not plan.log_path:
        return
    import json

    try:
        with open(plan.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    # BLE001: the calibration log is a diagnostic; an unwritable path never fails a measurement
    except Exception:  # noqa: BLE001
        return


class _StepArm:
    """Arm a step budget around ONE test invocation, degrading to an unbounded run (W#27).

    Entering can fail: a budget the test itself already opened does not nest, every
    ``sys.monitoring`` tool id may be held, an exclusive JUMP subscription may exist on the same
    code. A failure to MEASURE must never become a verdict, so the run then proceeds unbounded
    and uncounted (``counted`` False) — the wall clock bounds it, exactly as before the budget.
    """

    def __init__(self, codes: tuple[types.CodeType, ...], cap: int | None) -> None:
        self._codes = codes
        self._cap = cap
        self._cm: Any = None
        self._count: Any = None

    def __enter__(self) -> Self:
        if not self._codes:
            return self
        from Wesker.monitoring import step_budget

        cm = step_budget(self._codes, self._cap)
        try:
            self._count = cm.__enter__()
        # BLE001: a budget that cannot be opened (nesting, no tool id, exclusive overlap) leaves
        # the run uncounted and wall-bounded; instrumentation failure is never a verdict
        except Exception:  # noqa: BLE001
            return self
        except BaseException:
            # An abandonment landed as the budget opened (W#29: the check after `next()` returns
            # inside `__enter__`). Unwound from here, no `__exit__` would ever run, and the open
            # budget would refuse every later one as "nested", leaving them silently wall-only.
            # Close it now; a budget that never opened has nothing to close.
            with contextlib.suppress(Exception):
                cm.__exit__(None, None, None)
            raise
        self._cm = cm
        return self

    def __exit__(self, *exc: object) -> bool:
        if self._cm is not None:
            self._cm.__exit__(*exc)
        return False

    @property
    def counted(self) -> bool:
        return self._count is not None

    @property
    def iterations(self) -> int:
        return self._count.iterations if self._count is not None else 0

    @property
    def stopped(self) -> bool:
        return bool(self._count is not None and self._count.stopped)


def _run_test_with_timeout(
    test_fn: Callable[..., None],
    mutated_func: Any,
    patched: bool,
    timeout_ms: float,
    *,
    step_codes: tuple[types.CodeType, ...] = (),
    step_cap: int | None = None,
    step_sink: list[int] | None = None,
) -> str | None:
    """Run a single test function with a hard thread-based timeout.

    Returns a kill reason ("assertion", "exception", "crash"), an unresolved
    execution code ("undetermined", "diverged"), or None if the test passed.

    Select arguments before invoking the test (#47). A TypeError raised after
    entry is an execution outcome, never permission to retry without the mutant.

    ``step_codes`` arms a deterministic loop budget on the WORKER thread around the test body
    (W#27): the codes' backward jumps are counted and, with a ``step_cap``, the run is stopped
    the moment the count passes it. A stopped run is ``diverged`` whatever the test made of the
    stop — an observation our interruption perturbed is not evidence for a kill or a pass. The
    count is appended to ``step_sink`` when it was actually taken; argument selection runs before
    the budget opens, so only the test body is counted.

    AND ONE VALUE THAT IS NOT A KILL REASON: "uncontained" (#14). It means the timed-out
    worker outlived `abandon` and may still be running, so nothing measured after it is
    trustworthy. This list omitted it for a release, and three baseline callers written
    against the omission read `is not None` as "some kill reason" and filed a live worker as
    an inert test — a zero-evidence profile that then reported itself gateable. Callers must
    route the outcome through `baseline_probe_disposition`, which names the three states,
    rather than testing it against None.

    AND A SECOND: "nested_measurement" (#28). The test runs the engine, and because the caller
    holds the execution lock while it joins this worker, the nested acquire was refused instead
    of waiting for itself (`_refuse_nested_measurement`). The test was never measured, so this
    is neither a kill nor a pass. It cannot travel on the exception: the worker below catches
    `BaseException` (reading it "crash") and pytest's call wrapper catches it before that, so it
    is read off the worker's own record (`JoinedWorker.refusal`), written before the raise. An
    uncontained worker still outranks it — a live runaway poisons the process whatever else
    happened — and it outranks a contained timeout: a run that included a refused measurement
    is not evidence about the mutant however long it took.

    The timeout bounds the WAIT and, via `interrupt.abandon`, the thread itself — see there for what
    that can and cannot reach.
    """
    import contextlib
    import io

    from Wesker.monitoring import StepBudgetExceeded

    result_box: list[str | None] = [None]  # None = survived

    def _target() -> None:
        arm = _StepArm(step_codes, step_cap)
        try:
            call_args = () if patched else _test_call_args(test_fn, mutated_func)
            with arm:
                test_fn(*call_args)
        except StepBudgetExceeded:
            result_box[0] = "diverged"
        except AssertionError:
            result_box[0] = "assertion"
        # BLE001: any non-assertion exception from the test is a crash kill; the breadth
        # is the classification
        except Exception:  # noqa: BLE001
            result_box[0] = "crash"
        except (KeyboardInterrupt, SystemExit):
            raise
        # BLE001: interrupts re-raise above; what remains is read below, because a
        # declared failure is not a crash
        except BaseException as exc:  # noqa: BLE001
            # A test DECLARING failure is not a crash — see `_is_declared_failure`. Reading
            # it as one discards a real pin: `value_survivor_records` re-lists every
            # non-value kill, so a mutant killed by a `pytest.raises` contract came back as
            # an unpinned survivor, was re-classified killable off the same witness, and the
            # residual asked for an input that would write the same test and be discarded
            # again. That is not a slow path to a verdict; it is a loop with no exit.
            if isinstance(exc, StepBudgetExceeded):
                result_box[0] = "diverged"
            else:
                result_box[0] = "exception" if _is_declared_failure(exc) else "crash"
        finally:
            # A stop the test or target swallowed still perturbed the run it stopped: whatever
            # outcome followed is budget-relative, never a kill or a pass (W#27).
            if arm.stopped:
                result_box[0] = "diverged"
            if step_sink is not None and arm.counted:
                step_sink.append(arm.iterations)

    # A `JoinedWorker`, not a bare Thread: it records that THIS thread started it and is about to
    # join it, which is the edge a nested acquire inside the test checks before it waits (#28).
    thread = JoinedWorker(target=_target, daemon=True)
    # Isolate the discovered test's own stdout/stderr (argparse usage banners,
    # prints, logging) so consumer-test side-effects never pollute the engine's
    # report. Set up in the main thread around start+join so restoration is
    # guaranteed even when the worker hangs and is abandoned as a timeout.
    timed_out = False
    contained = True
    with (
        quarantined_output(),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        thread.start()
        # Timed out → STOP the runaway rather than abandoning it: the verdict is already decided
        # (below), so what is left is the thread itself, and a daemon thread is only reclaimed at
        # PROCESS exit — i.e. never, across a run. Every timeout used to leave one live thread
        # burning a core for the rest of the session, so later mutants timed out BECAUSE earlier
        # ones were still running and the failure compounded.
        #
        # The abandon and the unwind it triggers MUST happen INSIDE the redirect above, which is
        # why they are in here rather than after it. `redirect_stdout` restores the value IT
        # captured; the abandoned test's own frames may hold their own. A test — or any library it
        # called — that entered `redirect_stdout` and is cut mid-block unwinds through that
        # `__exit__` and reinstalls what IT saved, which is this StringIO. Run after the `with`
        # exited, that write lands AFTER our restoration and therefore wins: `sys.stdout` is left a
        # dead buffer for the rest of the PROCESS and every later print — the engine's own report
        # included — is discarded in silence. Measured on Regenesis: one JVM-backed test overran
        # the 5s cap and `detective diagnose` then exited 0 having printed nothing at all, which in
        # CI is an empty artifact and a green check. Unwinding in here means any such restore is
        # itself captured, and OUR `__exit__` is the last writer.
        #
        # `bounded_join` (interrupt) stops the runaway on EVERY exit from the wait — including this
        # thread itself being abandoned while parked in the join, which is what happens when a test
        # that runs the engine is traced by the engine's own baseline (the 2026-09-06 orphan).
        # `abandon` injects an async exception that CANNOT land while the worker is blocked OUTSIDE
        # the interpreter (subprocess/socket/C-extension) — it only lands at the next bytecode. If
        # the thread is still alive after the unwind allowance, the timed-out work is UNCONTAINED:
        # it may still be running and mutating shared state, so reporting it as a clean `undetermined`
        # is a false measurement. The caller must refuse to gate on it (#14).
        timed_out, contained = bounded_join(
            thread, timeout_ms / 1000.0, unwind_s=_ABANDON_UNWIND_S
        )

    if timed_out and not contained:
        # The join recorded the worker it could not stop without a name; this site knows the test
        # (W#29), so a refusal can say whose it was and where it is parked.
        from Wesker.ci import callable_test_id

        claim_abandoned(callable_test_id(test_fn))
        return "uncontained"
    # THE SIDE CHANNEL (#28): read after the join, where nothing the test or pytest caught can
    # have erased it. `result_box` says "crash" (or whatever the test made of the refusal).
    if thread.refusal:
        return thread.refusal
    if timed_out:
        return "undetermined"

    return result_box[0]


def _elapsed(start: float) -> float:
    return (time.monotonic() - start) * 1000


def _mutant_change(mutant: Mutant) -> str:
    """The single changed line, as ``'n >= 10 → n > 10'``.

    ``_mutant_diff`` promises a minimal diff but the mutators set ``original_node`` to the
    enclosing FunctionDef, so it unparses the WHOLE function twice — fine for the oracle
    synthesis that consumes it, useless as an annotation an engineer reads in a diff. This
    recovers the actual edit by line-diffing the two unparsed forms, which works precisely
    because they are the same function differing at one place.

    Returns "" when the change is not a single line (or cannot be unparsed) rather than
    guessing: the caller then falls back to the category description, which is vaguer but true.
    """
    try:
        original = ast.unparse(mutant.original_node)
        mutated = ast.unparse(mutant.mutated_node)
    # BLE001: ast.unparse raises whatever a malformed node trips; an edit that cannot be
    # rendered falls back to the category description
    except Exception:  # noqa: BLE001
        return ""
    if original == mutated:
        return ""

    o_lines = original.splitlines()
    m_lines = mutated.splitlines()
    matcher = difflib.SequenceMatcher(None, o_lines, m_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 1:
            return f"{o_lines[i1].strip()} → {m_lines[j1].strip()}"
        if tag == "delete" and i2 - i1 == 1:
            # Statement deletion (SDL): there is no replacement text to show, and saying so
            # is the whole point of the operator.
            return f"{o_lines[i1].strip()} → (statement deleted)"
        return ""
    return ""


def _mutant_diff(mutant: Mutant) -> str:
    """A minimal ``'- <original>\\n+ <mutated>'`` diff of the mutated node.

    Gives downstream oracle synthesis the specific change (e.g. ``n >= 5`` →
    ``n > 5``) rather than only the generic category description. Empty when the
    nodes can't be unparsed or don't differ textually.
    """
    try:
        original = ast.unparse(mutant.original_node).strip()
        mutated = ast.unparse(mutant.mutated_node).strip()
    # BLE001: as above, a node that cannot be unparsed has no diff to show
    except Exception:  # noqa: BLE001
        return ""
    return f"- {original}\n+ {mutated}" if original != mutated else ""


# ── Sampling & Profiling ──────────────────────────────────────────


def run_function_sampling(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    func_key: str,
    categories: set[MutationCategory],
    test_functions: list[Callable[..., None]],
    original_func: Callable[..., Any],
    budget_ms: float = 500,
    max_per_category: int = 3,
    per_mutant_timeout_ms: float = 500,
    seed: int | None = None,
) -> SamplingResult:
    """Inline sampling mode — generate ≤max_per_category mutants per category.

    Evaluates within time budget. This is the "active hypothesis testing"
    from §6.2: each sampled mutant tests whether the test suite distinguishes
    a specific behavioral dimension.

    Args:
        budget_ms: Total wall-clock budget for the entire sampling run.
        per_mutant_timeout_ms: Timeout for evaluating a single mutant.
            Separate from budget_ms to prevent one slow mutant from
            consuming the entire budget.
        seed: Convergence pass index for greedy dimension selection. Each value
            draws the next window of the (1−1/e)-optimal coverage order, so
            successive iterations extend coverage rather than re-roll a random
            subset. (Name retained for backward compatibility.)
    """
    start = time.monotonic()
    mutants = generate_mutants(
        func_node,
        categories,
        max_per_category=max_per_category,
        pass_index=seed or 0,
    )

    results_by_cat: dict[MutationCategory, CategoryResult] = {}
    budget_exhausted = False
    all_results: list[MutantResult] = []
    qualname = (
        func_key.split("::", 1)[1]
        if "::" in func_key
        else getattr(func_node, "name", None)
    )
    # func_key = 'rel/path.py::Qualname' — the (project-relative) source path callers know but do not
    # pass to evaluate_mutant (original_func is stubbed by some callers, so its co_filename is useless).
    source_path = func_key.split("::", 1)[0] if "::" in func_key else None
    # One loop budget per pass (W#27): each test's original count is measured once and reused by
    # every mutant of this function.
    step_plan = step_plan_from_env()

    for mutant in mutants:
        if _elapsed(start) > budget_ms:
            budget_exhausted = True
            break

        result = evaluate_mutant(
            mutant,
            test_functions,
            original_func,
            timeout_ms=per_mutant_timeout_ms,
            qualname=qualname,
            source_path=source_path,
            step_plan=step_plan,
            liveness_ceiling_ms=budget_ms - _elapsed(start),
        )
        all_results.append(result)

        cr = results_by_cat.setdefault(
            mutant.category, CategoryResult(category=mutant.category)
        )
        # Same denominator rule as the other two entry points (#18): a mutant that was never
        # built measures this engine, not the sampled suite. Sampling already reports a
        # PARTIAL universe, which is exactly why the partiality must stay honest — a harness
        # failure silently scored as a kill inflates the one number a sample is read for.
        disposition = mutant_disposition(
            result.constructed,
            result.installed,
            result.entered,
            True,
            result.killed,
            result.refusal,
            killed_by=result.killed_by,
        )
        if disposition not in SCORED_DISPOSITIONS:
            cr.unscored += 1
            cr.unscored_by[disposition] = cr.unscored_by.get(disposition, 0) + 1
        elif result.killed:
            cr.total += 1
            cr.killed += 1
            if result.killed_by == "assertion":
                cr.killed_by_assertion += 1
            elif result.killed_by == "exception":
                # Its own counter, never folded into assertion: `value_killed` needs it to
                # count, and a reader needs to still see WHICH contract pinned the mutant.
                cr.killed_by_exception += 1
            elif result.killed_by == "crash":
                cr.killed_by_crash += 1
        else:
            cr.total += 1
            cr.survived += 1

    per_cat = list(results_by_cat.values())
    total = sum(cr.total for cr in per_cat)
    killed = sum(cr.killed for cr in per_cat)
    survived = total - killed

    return SamplingResult(
        function_key=func_key,
        categories_tested=len(per_cat),
        total_mutants=total,
        total_killed=killed,
        total_survived=survived,
        survival_rate=survived / total if total > 0 else 0.0,
        per_category=per_cat,
        budget_exhausted=budget_exhausted,
        elapsed_ms=_elapsed(start),
    )


# How many mutants one isolated worker evaluates before it is recycled to a fresh process (#19).
# A reused interpreter can accumulate application state a per-test lifecycle does not reset (a
# singleton, a registry, a module cache); a bounded count discards that drift before it can perturb
# a verdict. Tunable; `should_recycle` treats 0 as "never recycle on count".
_ISOLATED_WORKER_RECYCLE = 100

# The isolated per-mutant wall (#19, W#27) is a LIVENESS bound, sized by `liveness_bound_ms`: the
# compute budget (10 reference seconds unless WESKER_COMPUTE_BUDGET_S says otherwise, which also covers
# pytest startup in a fresh worker) stretched by how much slower this machine runs a fixed reference
# workload, measured once per process. `select` returns as soon as the worker answers, so a generous
# bound never slows a normal mutant; it only sets how long a genuine hang runs before the process
# group is killed, and it moves with the machine so the same function reaches the same verdict on a
# slow one as on a fast one.


def _isolated_wall_s(
    per_mutant_timeout_ms: float, armed_cost_ms: float, refresh: bool = False
) -> float:
    """The wall one isolated mutant observation runs under, in seconds (W#27).

    Reads the calibrated slowdown and the compute budget and hands the arithmetic to
    `liveness_bound_ms`. ``refresh`` re-measures the machine first (a wall just fired).
    """
    from Wesker.monitoring import compute_budget_s, liveness_bound_ms, machine_slowdown

    slowdown, _ = machine_slowdown(refresh)
    bound_ms, _ = liveness_bound_ms(
        per_mutant_timeout_ms, compute_budget_s() * 1000.0, armed_cost_ms, slowdown
    )
    return bound_ms / 1000.0


def _isolated_scan(full_matrix: bool, run: IsolatedRun) -> dict[str, Any]:
    """The relation an isolated full-matrix scan measured, as MutantResult fields (Detective #145).

    Empty when the scan was not asked for. A scan that was asked for but did not come back (the
    unscanned re-run that follows a timeout or a memory cut) is ``killer_scan="cut"``: no row, and a
    named reason there is none, never an empty row that reads as "no test kills it".
    """
    if not full_matrix:
        return {}
    if run.killers is None:
        return {"killer_scan": "cut"}
    return {
        "killed_by_tests": [n for n, _ in run.killers],
        "killer_reasons": dict(run.killers),
        "unresolved_tests": list(run.unresolved_nodes),
        "killer_scan": killer_scan_standing(1, 1, len(run.unresolved_nodes)),
    }


def _isolated_result(
    mutant: Mutant, run: IsolatedRun, elapsed_ms: float, full_matrix: bool = False
) -> MutantResult:
    """One isolated worker verdict -> a MutantResult with the SAME inputs the in-process path feeds
    `mutant_disposition` (#18/#19).

    The worker now PROVES installation and entry (#18): `installed` is True only when an owner was
    rebound to the mutant, and `entry_disposition(ran, entered_probe)` names whether a node that ran
    actually CALLED it — so a mutant installed but never entered (a decorator/lru_cache/capture
    holding the original) scores `not_entered`, outside the denominator, instead of a false survivor.
    An empty run stays `unobserved` (entered=None, the conservative pre-#18 default) so a function
    whose covering tests never executed cannot read as fully specified. A timed-out run is unresolved, never a kill; a verdict that measured the HARNESS — the mutant would not compile, or its
    covering tests could not be collected — is `constructed=False`, scored `harness_error`.
    """
    if run.memory_cut:
        # W#21/W#45: the mutant hit the worker's address-space cap. ONE mutant with no verdict, the
        # shape `diverged` and `undetermined` have: named (`memory_cut`), unscored, never a kill and
        # never a survivor. The cap CONTAINED it (the worker is retired by the caller), so it is
        # `contained=True`: `contained=False` means "a worker is still alive", which stopped the whole
        # function after one mutant and listed the mutant as `containment_lost`.
        return MutantResult(
            mutant=mutant,
            killed=False,
            killed_by=MEMORY_CUT,
            contained=True,
            test_name=run.test_name,
            installed=run.installed,
            elapsed_ms=elapsed_ms,
        )
    _entered_map = {"entered": True, "not_entered": False, "unobserved": None}
    entered = _entered_map[entry_disposition(run.ran, run.entered_probe)]
    verdict = mutant_verdict(run.outcome)
    if verdict == "undetermined":
        return MutantResult(
            mutant=mutant,
            killed=False,
            killed_by="undetermined",
            contained=run.contained,
            test_name=run.test_name,
            uncontained_test=None if run.contained else run.test_name,
            installed=run.installed,
            entered=entered,
            elapsed_ms=elapsed_ms,
        )
    if run.write_blocked and run.constructed and not run.killed_by:
        # Detective #105: the run failed only because a write outside the test's authority was
        # prevented — pytest's exit code reads `failed`, but that failure is the guard's. Named, never
        # a kill; a node that killed the mutant on its own (`killed_by`) still stands below.
        return MutantResult(
            mutant=mutant,
            killed=False,
            contained=run.contained,
            installed=run.installed,
            entered=entered,
            refusal=WRITE_OUTSIDE_AUTHORITY,
            refused_test=run.write_blocked,
            blocked_writes=list(run.blocked_writes),
            elapsed_ms=elapsed_ms,
        )
    if run.original_also_fails and run.constructed and not run.killed_by:
        # #55: every node that failed under the mutant fails the same way against the ORIGINAL in the
        # same process state (the worker's control), so none of them detected a difference. pytest's
        # exit code reads `failed`; that failure is not the mutation's. Named, never a kill and never
        # a survivor -- the same code the in-process loop gives it.
        return MutantResult(
            mutant=mutant,
            killed=False,
            contained=run.contained,
            installed=run.installed,
            entered=entered,
            refusal=ORIGINAL_ALSO_FAILS,
            refused_test=run.original_also_fails[0],
            elapsed_ms=elapsed_ms,
        )
    if not run.constructed or verdict == "harness":
        return MutantResult(
            mutant=mutant,
            killed=False,
            constructed=False,
            contained=run.contained,
            elapsed_ms=elapsed_ms,
        )
    if run.diverged and not run.killed_by:
        # W#27: a node's loop budget stopped the mutant and no node killed it. pytest's exit code
        # reads the stopped node as a failure; the budget makes it the named non-kill `diverged`.
        return MutantResult(
            mutant=mutant,
            killed=False,
            killed_by="diverged",
            test_name=run.test_name,
            contained=run.contained,
            installed=run.installed,
            entered=entered,
            elapsed_ms=elapsed_ms,
        )
    if verdict == "killed":
        return MutantResult(
            mutant=mutant,
            killed=True,
            killed_by=run.killed_by or "crash",
            test_name=run.test_name,
            contained=run.contained,
            installed=run.installed,
            entered=entered,
            elapsed_ms=elapsed_ms,
            **_isolated_scan(full_matrix, run),
        )
    return MutantResult(
        mutant=mutant,
        killed=False,
        contained=run.contained,
        installed=run.installed,
        entered=entered,
        elapsed_ms=elapsed_ms,
        **_isolated_scan(full_matrix, run),
    )


def _isolated_step_caps(
    step_plan: StepPlan | None,
    selected: list[tuple[Callable[..., None], str]],
    original_func: Any,
    root: str,
    per_mutant_timeout_ms: float,
) -> tuple[dict[str, int], float]:
    """The per-node loop budgets an isolated worker gets, and what reaching them costs (W#27).

    The ORIGINAL is counted HERE, in the parent, through `_run_test_with_timeout` — the same regime
    the session baseline already runs these tests in — once per pass per test. Counting inside the
    worker would either run nodes a mutant's first value kill short-circuits (an upfront pass,
    inside the request's own timeout) or share one node's fixtures between the original's run and
    the mutant's (a count inside the call phase), which could manufacture a kill. Calibration mode
    (``enforce=False``) sends no budgets: it is measured in-process.
    """
    if step_plan is None or not step_plan.enforce or original_func is None:
        return {}, 0.0
    original_codes = _step_codes_of(original_func)
    if not original_codes:
        return {}, 0.0
    from Wesker.ci import callable_test_id
    from Wesker.isolation import isolated_selector_key
    from Wesker.monitoring import STEP_ITERATION_US, mutant_step_cap

    _measure_original_steps(
        step_plan,
        [call for call, _selector in selected],
        original_func,
        original_codes,
        _original_count_wall_ms(per_mutant_timeout_ms),
    )
    caps: dict[str, int] = {}
    cost_ms = 0.0
    for call, selector in selected:
        key = callable_test_id(call)
        state, count = step_plan.originals.get(key, ("unmeasured", 0))
        code, cap = mutant_step_cap(state, count, step_plan.factor, step_plan.floor)
        if code == "armed" and cap is not None:
            caps[isolated_selector_key(root, selector)] = cap
            cost_ms += (
                step_plan.original_ms.get(key, 0.0) + cap * STEP_ITERATION_US / 1000.0
            )
    return caps, cost_ms


def _named_run(
    run: IsolatedRun,
    identities: dict[str, str],
    selector_key: Callable[[str], str],
) -> IsolatedRun:
    """The worker's node ids in the kill vocabulary: every test a run names, by `callable_test_id`
    (Detective #145 adds the scan's killers and unresolved nodes to the first-failing node and the
    nodes the original control voided)."""
    from dataclasses import replace

    def named(node: str) -> str:
        return identities.get(selector_key(node), node)

    if run.test_name:
        run = replace(run, test_name=named(run.test_name))
    if run.original_also_fails:
        run = replace(
            run, original_also_fails=tuple(named(n) for n in run.original_also_fails)
        )
    if run.killers is not None:
        run = replace(
            run,
            killers=tuple((named(n), r) for n, r in run.killers),
            unresolved_nodes=tuple(named(n) for n in run.unresolved_nodes),
        )
    return run


def worker_succession(alive: bool, memory_cut: bool) -> str:
    """What becomes of the isolated worker after one mutant (#45, pure — pinned).

      "keep"                 the worker answered and holds nothing the next mutant could inherit.
      "replace_dead"         the worker is gone (a wall killed its group, or it died): a fresh one.
      "replace_memory_cut"   the worker's address-space cap stopped the mutant. The process lives, but
                             what the runaway had allocated is not given back before it answers (the
                             failing test's traceback keeps the frames that hold it), so the NEXT
                             mutant starts inside a nearly full address space and reads as a memory cut
                             for an allocation it never made. Measured on the hog fixture: a mutant
                             that returns `None` was a memory cut after a runaway and an assertion kill
                             before one, so which mutants were "cut" depended on the order they ran in.
                             A fresh worker per cut makes a mutant's verdict its own.

    A dead worker outranks a cut one: there is nothing to retire.
    """
    if not alive:
        return "replace_dead"
    return "replace_memory_cut" if memory_cut else "keep"


def _wrapper_cause_of(
    original_func: Any,
    func_name: str | None,
    qualname: str | None,
    source_path: str | None,
    box: list[Any],
    scoped: list[Callable[..., None]],
    line_cov: dict[str, list[int]],
    truncated: set[str],
) -> Callable[[MutantResult], str]:
    """The `cause_of` an isolated evaluation consults before a second look (#18).

    The holder scan runs once per function (``box`` caches it) and only when a mutant was not entered;
    ``scoped``, ``line_cov`` and ``truncated`` are the values of the evaluation being decided; the
    callback is consulted inside that same evaluation, before any of them can be rebuilt.
    """

    def cause(result: MutantResult) -> str:
        if box[0] is None:
            box[0] = _original_holders(original_func, func_name, qualname, source_path)
        return _not_entered_detail(result, scoped, line_cov, truncated, *box[0])[
            "cause"
        ]

    return cause


_HOOK_REPAIRABLE_CAUSES = (
    "decorator_wrapper",
    "pre_bound_reference",
    "captured_at_import",
)


def robust_retry_standing(disposition: str, cause: str, robust_run: bool) -> str:
    """Whether a mutant's plain install earns a second look through the import hook (#18, pure — pinned).

    The plain install rebinds names AFTER the target and its tests imported. Whatever took a reference to
    the original AT IMPORT keeps calling it, so the mutant is installed and never entered: a decorator or
    `lru_cache`, an alias (`FEE = fee`, `from m import fn as alias`), a dict of handlers, a default
    argument, a partial. The hook compiles the target module with the function's definition replaced by the
    mutant's, so every one of those captures the MUTANT, which is exactly what it repairs. The other causes
    have a repair it does not perform (nothing reached the function; a holder the scan could not find; no
    reach data), and re-running them would only repeat the verdict.

      "reevaluate_with_hook"  ``not_entered`` or ``not_installed`` with cause ``decorator_wrapper``,
                              ``pre_bound_reference`` or ``captured_at_import``, not already hooked. The
                              isolated worker reads a wrapper whose code lives in another module as
                              ``not_installed`` (no site could be rebound), the in-process path as
                              ``not_entered``; the holder scan names the same cause for both.
      "keep"                  anything else: the plain verdict stands.
    """
    if robust_run:
        return "keep"
    if (
        disposition in ("not_entered", "not_installed")
        and cause in _HOOK_REPAIRABLE_CAUSES
    ):
        return "reevaluate_with_hook"
    return "keep"


def robust_adoption_standing(
    constructed: bool, entered: bool | None, timed_out: bool, memory_cut: bool
) -> str:
    """Whether the hooked evaluation replaces the plain verdict (#18, pure — pinned).

    "adopt"       the hook built and installed the mutant and a test POSITIVELY entered it: the
                  entry acknowledgement is what makes the outcome a kill or a survivor.
    "keep_first"  anything else (the target was already imported, the definition could not be
                  replaced, no test entered it, a wall or the memory cap stopped it): the plain
                  `not_entered` stands. A harness failure of the second look never becomes a
                  `harness_error` for a mutant the first look had installed.
    """
    if timed_out or memory_cut or not constructed:
        return "keep_first"
    return "adopt" if entered is True else "keep_first"


def _evaluate_isolated(
    worker: IsolatedMutantWorker | None,
    mutant: Mutant,
    scoped_tests: list[Callable[..., None]],
    iso_ctx: tuple[str, str, str, int, int | None],
    per_mutant_timeout_ms: float,
    step_plan: StepPlan | None = None,
    original_func: Any = None,
    full_matrix: bool = False,
    cause_of: Callable[[MutantResult], str] | None = None,
) -> tuple[MutantResult, IsolatedMutantWorker | None, IsolatedRun | None]:
    """Evaluate one mutant in a killable isolated worker, recycling the worker when spent (#19).

    ``cause_of`` names why an unentered result was not entered (the caller's `not_entered_cause`). A
    mutant whose plain install was `not_entered` or `not_installed` with a cause the hook repairs (`robust_retry_standing`) gets ONE second look in
    a fresh worker whose import hook installs the mutant before the target imports (#18); the second
    verdict replaces the first only when a test entered the mutant (`robust_adoption_standing`).

    Returns the verdict AND the (possibly fresh) worker, which the caller threads forward — a hang
    or a reached recycle cap retires the current worker and a new one takes the next mutant. A mutant
    whose covering tests carry no real pytest nodeid (the whole scoped set is empty) is a plain
    survivor — `entered=None -> survived_after_entry`, matching the in-process empty-scope path — and
    is NEVER handed to pytest with an empty argv, which would collect the ENTIRE suite instead.

    THE TIMEOUT IS THE CONFIGURED CAP, NOT THE IN-PROCESS ADAPTIVE ALLOWANCE. The allowance the loop
    tightens per mutant is calibrated for a bare in-process function CALL (microseconds); the isolated
    worker runs a whole pytest invocation per mutant (tens to hundreds of ms), so the allowance
    expires mid-collection and every slower mutant reads as a spurious `undetermined` — a verdict
    that depends on how fast the machine happened to be. The cap, floored to cover pytest startup, is
    the hang bound instead; `select` returns the instant the worker answers, so the generous floor
    costs a normal mutant nothing and only bounds a true runaway.
    """
    from Wesker.ci import callable_node_id, callable_origin, callable_test_id
    from Wesker.isolation import isolated_selector_key, isolated_test_selection
    from Wesker.monitoring import liveness_action

    root, target, qualname, recycle_cap, mem_limit = iso_ctx
    node_ids = []
    identities = {}
    selected: list[tuple[Callable[..., None], str]] = []

    def selector_key(selector):
        return isolated_selector_key(root, selector)

    for call in scoped_tests:
        raw = callable_node_id(call)
        origin = callable_origin(call)
        code = getattr(call, "__code__", None)
        plain = bool(origin and code is not None and code.co_name == raw)
        selection = isolated_test_selection(raw, plain)
        if selection == "unavailable":
            return (
                MutantResult(mutant=mutant, killed=False, constructed=False),
                worker,
                None,
            )
        selector = f"{origin}::{raw}" if selection == "collect_plain" else raw
        node_ids.append(selector)
        identities[selector_key(selector)] = callable_test_id(call)
        selected.append((call, selector))
    if not node_ids:
        return MutantResult(mutant=mutant, killed=False, elapsed_ms=0.0), worker, None
    step_caps, armed_cost_ms = _isolated_step_caps(
        step_plan, selected, original_func, root, per_mutant_timeout_ms
    )
    if (
        worker is None
        or not worker.alive
        or should_recycle(worker.evaluated, recycle_cap)
    ):
        if worker is not None:
            worker.close()
        worker = IsolatedMutantWorker(
            root, [], target, qualname, mem_limit_bytes=mem_limit
        )
    try:
        # A yield wrapper's own node is a marker that defines nothing (see isolated_mutant_node).
        source = ast.unparse(isolated_mutant_node(mutant))
    # BLE001: an un-unparseable mutant is un-evaluable: conservative survivor
    except Exception:  # noqa: BLE001
        return MutantResult(mutant=mutant, killed=False, elapsed_ms=0.0), worker, None
    # The hang bound must not decide what a loop budget decides (W#27): an armed observation's wall
    # covers reaching every cap on top of the compute budget that already covers pytest startup.
    timeout_s = _isolated_wall_s(per_mutant_timeout_ms, armed_cost_ms)
    t0 = time.monotonic()
    try:
        run = worker.evaluate(
            source,
            timeout_s,
            node_ids=node_ids,
            step_caps=step_caps or None,
            full_matrix=full_matrix,
        )
        if full_matrix and (run.timed_out or run.memory_cut):
            # The scan runs nodes the unscanned run stops before, and one of them hung or hit the
            # memory cap: that must not replace a verdict the unscanned run reaches (Detective #145).
            # Measure the mutant the way it is measured without the scan, on a fresh worker if the hang
            # or the cap retired this one; the relation is then not claimed for it (`killer_scan="cut"`).
            if worker_succession(worker.alive, run.memory_cut) != "keep":
                worker.close()
                worker = IsolatedMutantWorker(
                    root, [], target, qualname, mem_limit_bytes=mem_limit
                )
            run = worker.evaluate(
                source, timeout_s, node_ids=node_ids, step_caps=step_caps or None
            )
        if liveness_action(run.timed_out, run.contained, 1) == "retry":
            # A wall that fires once may have met a stall, not a mutant that never ends (W#27): the
            # machine is measured again (keeping the slower reading) and the mutant is run once more
            # on a fresh worker. A second fire is `undetermined`, below, in `_isolated_result`.
            worker.close()
            worker = IsolatedMutantWorker(
                root, [], target, qualname, mem_limit_bytes=mem_limit
            )
            run = worker.evaluate(
                source,
                _isolated_wall_s(per_mutant_timeout_ms, armed_cost_ms, refresh=True),
                node_ids=node_ids,
                step_caps=step_caps or None,
            )
    except BaseException:
        worker.close()
        raise
    run = _named_run(run, identities, selector_key)
    if worker_succession(worker.alive, run.memory_cut) == "replace_memory_cut":
        # Retired HERE, so the next mutant opens a fresh one (the caller threads `None` forward).
        worker.close()
        worker = None
    first = _isolated_result(mutant, run, _elapsed(t0), full_matrix)
    if cause_of is not None:
        disposition = mutant_disposition(
            first.constructed,
            first.installed,
            first.entered,
            True,
            first.killed,
            first.refusal,
            killed_by=first.killed_by,
        )
        cause = (
            cause_of(first) if disposition in ("not_entered", "not_installed") else ""
        )
        if robust_retry_standing(disposition, cause, False) == "reevaluate_with_hook":
            hooked = IsolatedMutantWorker(
                root, [], target, qualname, mem_limit_bytes=mem_limit
            )
            try:
                second_run = hooked.evaluate(
                    source,
                    timeout_s,
                    node_ids=node_ids,
                    step_caps=step_caps or None,
                    full_matrix=full_matrix,
                    robust=True,
                )
            finally:
                hooked.close()
            second_run = _named_run(second_run, identities, selector_key)
            second = _isolated_result(mutant, second_run, _elapsed(t0), full_matrix)
            if (
                robust_adoption_standing(
                    second.constructed,
                    second.entered,
                    second_run.timed_out,
                    second_run.memory_cut,
                )
                == "adopt"
            ):
                return second, worker, second_run
    return first, worker, run


def next_routing_action(
    has_open_obligations: bool,
    has_remaining_items: bool,
    containment_lost: bool,
) -> str:
    """Decide the next step of an item-incremental widen — the stop/continue rule (#15, pure — pinned).

    The widen traces routed tests in stratum order to discharge a seed's remaining PROOF OBLIGATIONS,
    and must trace only as far as it needs to. "Open obligation" is the NORMALIZED proof fact, never
    `bool(surviving_mutants)`: a surviving mutant, a provisionally-equivalent mutant the seed's partial
    basis could not disprove (the converged path widens these deliberately — an empty/partial seed can
    misclassify a mutant equivalent), OR an uncovered executable target line all count.

    * ``not has_open_obligations`` — every mutation/equivalence AND line obligation is discharged.
      ``"complete"``: stop now. Tracing the remaining eligible items cannot change a settled verdict —
      a killed mutant stays killed, a covered line stays covered — so the low-stratum unknowns are
      never traced. This is the efficiency win, and it is checked FIRST: a fully-discharged run is
      complete even if containment was later lost, because nothing negative rests on the trace.
    * ``containment_lost`` — a budget cut, a truncation, or an uncontained worker crossed the run
      mid-widen, so an obligation could not be resolved. A negative conclusion is valid only once
      every unknown is resolved, so an unfinished widen yields ``"unresolved"`` — a typed non-gateable
      result, never a false gap.
    * ``has_remaining_items`` — an eligible test remains that MIGHT discharge an obligation:
      ``"trace_next"``, widen one more stratum/micro-batch and re-evaluate.
    * otherwise every eligible unknown was traced and an obligation still stands — ``"gap"``: the
      honest specification gap, sound relative to the ELIGIBLE set — the strata the driver handed
      over as ``widen_tests``, its APPLICABLE set, not the whole collection. Discovery is an
      efficiency device for finding ONE function's applicable tests, never a proof of a negative over
      the suite; Detective (2026-09-05) hands over the ``caller_reaches`` stratum only and discloses
      the rest as "not consulted", so a missed dynamic reacher under-counts the floor (one redundant
      generated test), never the ceiling. The driver states that boundary; this rule is sound within it.
    """
    if not has_open_obligations:
        return "complete"
    if containment_lost:
        return "unresolved"
    if has_remaining_items:
        return "trace_next"
    return "gap"


def measurement_entry_disposition(active_owner: int | None) -> str:
    """Refuse recursive profiling before any baseline runs (#28, pure — pinned)."""
    return "begin" if active_owner is None else "nested_measurement"


_MEASUREMENT_THREADS: set[int] = set()
# An RLock, taken only through `acquire_unstranded` (W#29): a measurement nested in an abandonable
# worker enters here, and on 3.14 a `with` over a contended lock strands it at the call's check.
# The depth test that undoes an interrupted acquire needs an RLock's recursion count; nothing
# under this lock re-enters it, so re-entrancy changes no behaviour.
_MEASUREMENT_REGISTRY_LOCK = threading.RLock()


def _measurement_boundary(fn):
    """Guard the entire measurement, including baselines that run before mutant locking (#28)."""

    @functools.wraps(
        fn, assigned=("__module__", "__name__", "__qualname__", "__doc__"), updated=()
    )
    def _wrapped(*args, **kwargs):
        tid = threading.get_ident()
        registered = False
        try:
            acquire_unstranded(_MEASUREMENT_REGISTRY_LOCK)
            try:
                owner = next(
                    (t for t in (tid, *starter_chain()) if t in _MEASUREMENT_THREADS),
                    None,
                )
                disposition = measurement_entry_disposition(owner)
                if disposition == "begin":
                    # Cleanup covers cancellation during registration as well as the body.
                    registered = True
                    _MEASUREMENT_THREADS.add(tid)
            finally:
                _MEASUREMENT_REGISTRY_LOCK.release()
            if disposition == "nested_measurement":
                assert owner is not None
                mark_refusal(disposition, owner)
                raise MeasurementRefused(disposition, owner)
            # The harness is calibrated once, here, at the start of the first measurement and before
            # the function's own clock starts (W#27): the reading costs a fraction of a second, which
            # is not the budget of the profile that happens to be first.
            from Wesker.monitoring import machine_slowdown

            machine_slowdown()
            return fn(*args, **kwargs)
        finally:
            if registered:
                acquire_unstranded(_MEASUREMENT_REGISTRY_LOCK)
                try:
                    _MEASUREMENT_THREADS.discard(tid)
                finally:
                    _MEASUREMENT_REGISTRY_LOCK.release()

    return _wrapped


def _note_relation_row(
    mutant: Mutant,
    result: MutantResult,
    scoped: list[Callable[..., None]],
    rows: dict[str, dict[str, str]],
    incomplete: set[str],
    seen: dict[str, set[str]],
    mutants: dict[str, Mutant],
) -> None:
    """Keep one scored killed mutant's row of the per-test relation (Detective #145).

    The row is what the scan measured, never reconstructed from the first-killer credit; a scan that
    was not whole (`killer_scan` other than "complete") is remembered, and the test ids the mutant was
    evaluated against, so the widen can complete the row over tests it traces later.
    """
    from Wesker.ci import callable_test_id

    description = mutant.description
    rows[description] = dict(result.killer_reasons)
    mutants[description] = mutant
    seen[description] = {callable_test_id(t) for t in scoped}
    if result.killer_scan != "complete" or not result.killer_reasons:
        incomplete.add(description)


def _complete_relation_rows(
    rows: dict[str, dict[str, str]],
    incomplete: set[str],
    seen: dict[str, set[str]],
    mutants: dict[str, Mutant],
    tests_for: Callable[[Mutant], list[Callable[..., None]]],
    original_func: Callable[..., Any] | None,
    qualname: str | None,
    source_path: str | None,
    step_plan: StepPlan | None,
    baseline_ms: float | None,
    per_mutant_timeout_ms: float,
    budget_ms: float | None,
    start: float,
    uncontained_results: list[MutantResult],
) -> tuple[bool, bool]:
    """Scan each killed mutant against the tests the widen put in scope after it was evaluated.

    Returns ``(all_contained, budget_exhausted)`` for the profile. A mutant killed by the seed and
    reached by a widened test gets that test's cell; a mutant whose scope did not grow is untouched.
    The verdict of a mutant is never revisited here, only its row.
    """
    from Wesker.ci import callable_test_id

    all_contained = True
    for description in sorted(rows):
        mutant = mutants[description]
        extra = [
            t for t in tests_for(mutant) if callable_test_id(t) not in seen[description]
        ]
        if not extra:
            continue
        if budget_ms is not None and _elapsed(start) > budget_ms:
            return all_contained, True
        remaining = (
            budget_ms - _elapsed(start)
            if budget_ms is not None
            else _unbounded_ceiling_ms(per_mutant_timeout_ms)
        )
        res = evaluate_mutant(
            mutant,
            extra,
            original_func,
            timeout_ms=_machine_allowance(
                baseline_ms, per_mutant_timeout_ms, remaining
            ),
            qualname=qualname,
            source_path=source_path,
            step_plan=step_plan,
            liveness_ceiling_ms=remaining,
            record_all_killers=True,
        )
        if not res.contained:
            all_contained = False
            uncontained_results.append(res)
        for test_id, reason in res.killer_reasons.items():
            rows[description][test_id] = stronger_kill_reason(
                rows[description].get(test_id), reason
            )
        seen[description] |= {callable_test_id(t) for t in extra}
        if res.killer_scan != "complete":
            incomplete.add(description)
        if not all_contained:
            break
    return all_contained, False


@_measurement_boundary
def run_function_profiling(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    func_key: str,
    categories: set[MutationCategory],
    test_functions: list[Callable[..., None]],
    # Optional in fact and by design: `evaluate_mutant` degrades to an empty namespace when
    # no original is supplied, and says so. Declaring it required made every honest caller
    # silence the checker at the call site, which is where a real type error would have shown.
    original_func: Callable[..., Any] | None,
    per_mutant_timeout_ms: float = 5000,
    budget_ms: float | None = None,
    mem_budget_mb: int | None = None,
    max_per_category: int = 0,
    pass_index: int = 0,
    progress: Callable[[int, int, float], None] | None = None,
    scope_tests: bool = True,
    mutant_slice: tuple[int, int] | None = None,
    precomputed_line_data: tuple[dict[str, list[int]], list[str]] | None = None,
    pregenerated: list[Mutant] | None = None,
    trace_budget_s: float | None = DEFAULT_TRACE_BUDGET_S,
    trace_progress: Callable[[int, int, float], None] | None = None,
    trace_session_budget_s: float | None = DEFAULT_TRACE_SESSION_BUDGET_S,
    isolated: bool = False,
    check_determinism: bool = False,
    worker_mem_limit_mb: int | None = None,
    is_pure: bool = False,
    widen_tests: list[Callable[..., None]] | None = None,
    observed_return_types: frozenset[str] | None = None,
    full_matrix: bool = False,
) -> ProfilingResult:
    """Profiling mode — generate mutants (exhaustive by default), evaluate with budget.

    ``progress(done, total, elapsed_ms)`` — optional callback invoked before each mutant
    evaluation AND once at the end (done == total). ``total`` is known up front (the
    generated mutant count), so a caller can stream ``K/N`` with a running-average ETA and
    a final completion line. Cheap: one function call per mutant; throttling is the caller's.

    Returns full survival profile with kill matrix for convergence analysis.
    Result has coverage_depth="profiled" and is_gateable=True.

    Args:
        per_mutant_timeout_ms: Timeout for evaluating a single mutant.
        budget_ms: Optional total wall-clock budget. None means unlimited.
            When exceeded, returns partial results with budget_exhausted=True.
        max_per_category: 0 (default) tests every mutant — exhaustive / comprehensive,
            identical to classical mutation testing. N > 0 tests the N greedily-selected
            (``(1−1/e)``-optimal) mutants per category — fast mode.
        pass_index: Convergence pass; pass p draws the greedy window
            [p·max_per_category, (p+1)·max_per_category), so successive passes extend
            coverage rather than re-roll the same subset.
        scope_tests: When True (default), each mutant is evaluated only against the tests
            that EXECUTE its mutated line (test-impact selection) — a verdict-preserving
            speedup, since a test that never runs the mutated line behaves identically under
            the mutation. False evaluates every mutant against the full set (the A/B baseline
            for verifying the scoping is bit-identical).
        full_matrix: When True, every test that reaches a mutant is run against it and the result
            carries ``kill_relation``: for each killed mutant EVERY test that kills it, with that
            test's own kill reason (Detective #145). Default False, because it runs tests a
            first-killer run skips. It adds a field and changes no verdict: each mutant's killed /
            survived / unscored disposition and its ``killed_by`` are what they are with it off, in
            both execution modes.
    """
    start = time.monotonic()
    _baseline_cost_before = baseline_build_seconds()
    # Reuse a caller's already-generated mutant list when given (an adaptive probe generates
    # once and hands the same list to both the probe and the follow-up run), else generate.
    # Deterministic, so the reused list is identical to a fresh generation here.
    mutants = (
        pregenerated
        if pregenerated is not None
        else generate_mutants(
            func_node,
            categories,
            max_per_category=max_per_category,
            pass_index=pass_index,
            observed_return_types=observed_return_types,
        )
    )
    # Statically subsumed mutants (Task W) are decided over the FULL generated list, before the shard
    # slice below: the set is a property of the function, so every shard of one run carries the same
    # set and a merge can union them. Structure only; nothing here runs a mutant.
    static_subsumed = static_subsumption(func_node, mutants)
    # Shard for parallel evaluation: generation is deterministic, so mutants[a:b] here is
    # the SAME set a serial run would evaluate at those indices — a worker owns one slice
    # and the parent merges. The baseline line-coverage/failing pass below still runs over
    # the full test set (cheap, and each shard needs the same coverage map for scoping).
    if mutant_slice is not None:
        mutants = mutants[mutant_slice[0] : mutant_slice[1]]

    # Baseline line-coverage pass over the UNMUTATED function (the second completeness
    # axis) plus the test-impact scoping resolver built from it. Each test runs once
    # against the original under a tracer; the mutation loop below stays untraced (and
    # fast). Degrades to the full test set when the original/line data is unavailable.
    qualname = (
        func_key.split("::", 1)[1]
        if "::" in func_key
        else getattr(func_node, "name", None)
    )
    # func_key = 'rel/path.py::Qualname' — the (project-relative) source path callers know but do not
    # pass to evaluate_mutant (original_func is stubbed by some callers, so its co_filename is useless).
    source_path = func_key.split("::", 1)[0] if "::" in func_key else None

    _trace_truncated: set[str] = set()
    _baseline_uncontained: set[str] = set()
    _arc_cov: dict[str, list[tuple[int, int]]] = {}
    # Typed baseline outcomes and incompletely-observed reach (#17), as the scope's baseline saw them
    # — read for the ledger only when no session baseline exists (the session's own are read below).
    _scope_outcomes: dict[str, str] = {}
    _scope_reach: dict[str, str] = {}
    # Each fallback-routed mutant's typed-unknown remainder (#31), kept current by every resolver this
    # run builds — initial, freshened, and each widen step — and stamped on the survivors at the end.
    _unscreened: dict[str, dict[str, Any]] = {}
    _tests_for, line_cov, exec_lines, failing = _build_test_scope(
        func_node,
        test_functions,
        original_func,
        scope_tests,
        precomputed_line_data,
        qualname,
        trace_budget_s,
        _trace_truncated,
        trace_progress,
        trace_session_budget_s,
        _baseline_uncontained,
        _arc_cov,
        outcomes_out=_scope_outcomes,
        reach_out=_scope_reach,
        unscreened_out=_unscreened,
    )
    # The session baseline is built once, by whichever function is profiled first (W#29): that cost is
    # the session's, not this function's, so it is not charged to this function's budget or reported as
    # its elapsed time.
    start += baseline_build_seconds() - _baseline_cost_before
    # Before the mutation loop: re-observe this function's covering tests fresh, so a warm run's
    # replayed reach is promoted back to admissible and the certificate rests on this session (#20).
    # If it spliced, RE-DERIVE the whole scope from the freshened basis with FRESH containers — else
    # the ledger below keeps the pre-freshen local coverage/arcs and relabels those STALE cached
    # lines admissible, and stale truncated/uncontained flags would union back in. `None` precomputed
    # forces the re-read off the freshened SessionBaseline, not the pre-freshen local data.
    if _freshen_proof_covering(test_functions, line_cov, exec_lines, scope_tests):
        _trace_truncated = set()
        _baseline_uncontained = set()
        _arc_cov = {}
        _tests_for, line_cov, exec_lines, failing = _build_test_scope(
            func_node,
            test_functions,
            original_func,
            scope_tests,
            None,
            qualname,
            trace_budget_s,
            _trace_truncated,
            trace_progress,
            trace_session_budget_s,
            _baseline_uncontained,
            _arc_cov,
            unscreened_out=_unscreened,
        )

    # #31 — SCREEN ON DEMAND where this run cannot widen. In-process, an unscreened consulted test is
    # screened by the item-incremental widen below (a survivor keeps it going until the test is
    # traced), so holding it back from the fallback costs nothing in the end. The ISOLATED mode never
    # widens (`not isolated` there): its seed's unknowns would stay unscreened, and so unknown, for
    # EVERY mutant they could kill. Measured: `detective audit` (isolated only) of a private helper
    # tested solely through its public caller — an EMPTY seed, the caller tests all widen-admitted —
    # fell from 8/13 value-pinned to 0/13. So here they are screened up front, once, through the same
    # `expand` the widen uses (seed(A) + expand(B) is a full trace over A∪B), and the scope re-derived
    # from it — the isolated run then rests on the basis an exhaustive widen reaches in-process.
    if isolated and widen_tests:
        _iso_holder = _SESSION_BASELINE.get()
        _iso_sb = session_baseline()
        if (
            _iso_holder is not None
            and _iso_sb is not None
            and _iso_sb.outcomes is not None
        ):
            from Wesker.ci import callable_test_id as _ctid_screen

            _screen = [
                t for t in widen_tests if _ctid_screen(t) not in _iso_sb.outcomes
            ]
            if _screen:
                _iso_holder.expand(_screen, persist=False)
                _iso_holder.flush()
                # Re-derive from the screened basis with FRESH containers, as the freshen path does —
                # an `expand` that degraded invalidated the holder, and this read then rebuilds it whole.
                _trace_truncated = set()
                _baseline_uncontained = set()
                _arc_cov = {}
                _tests_for, line_cov, exec_lines, failing = _build_test_scope(
                    func_node,
                    test_functions,
                    original_func,
                    scope_tests,
                    None,
                    qualname,
                    trace_budget_s,
                    _trace_truncated,
                    trace_progress,
                    trace_session_budget_s,
                    _baseline_uncontained,
                    _arc_cov,
                    unscreened_out=_unscreened,
                )

    # Live baseline for the adaptive per-mutant allowance (#13): time the ORIGINAL over the tests
    # once, untraced (the mutant loop is untraced too). None → fall back to the configured cap.
    # Time only the COVERING tests (closeout #3): those are the ones the mutant loop actually runs.
    # Sizing over the whole collection re-runs the unknowns a target-first seed deliberately deferred
    # — the fixture-execution cost that dominated ARC — and over-sizes the allowance. Under scope
    # the covering set is exactly `line_cov`'s keys; unscoped (the A/B path) keeps the full set.
    from Wesker.ci import callable_test_id as _ctid_for_sizing

    _sizing_tests = (
        [t for t in test_functions if _ctid_for_sizing(t) in line_cov]
        if scope_tests and line_cov
        else test_functions
    )
    baseline_ms, _sizing_uncontained = _measure_scoped_baseline(
        _sizing_tests, original_func, per_mutant_timeout_ms
    )
    if _sizing_uncontained:
        _baseline_uncontained.add(_sizing_uncontained)

    results_by_cat: dict[MutationCategory, CategoryResult] = {}
    kill_matrix: dict[str, list[str]] = {}
    # The per-test relation (Detective #145), kept only under `full_matrix`: each scored killed mutant's
    # row, the mutants whose scan was not whole, the test ids each was evaluated against (so the widen
    # can complete a row for tests it traced later), and the mutant objects to do that with.
    relation_rows: dict[str, dict[str, str]] = {}
    relation_incomplete: set[str] = set()
    relation_seen: dict[str, set[str]] = {}
    relation_mutants: dict[str, Mutant] = {}
    survivor_records: list[dict] = []
    killed_records: list[dict] = []
    # Which mutants `unscored_by` counts, and why (#28).
    unscored_records: list[dict] = []
    # The Mutant objects of survivors, for the target-first widen pass to re-evaluate against unknowns.
    _survivor_mutants: dict[str, Mutant] = {}
    # Crash-killed mutants whose search for a VALUE killer is still open (B-classes, ruling 7), each
    # with the test ids already run against it: the widen runs only the tests it adds.
    _crash_open: dict[str, tuple[Mutant, set[str]]] = {}
    # The open obligations among them that are currently REFUSED (#28): accounted unscored under
    # this disposition, but re-evaluated by the widen like a survivor, since an unknown may kill them.
    _refused_open: dict[str, str] = {}
    # What holds the original, scanned ONCE per profile and only if some mutant is not entered (#18).
    _holders: tuple[list[dict[str, str]], str] | None = None
    budget_exhausted = False
    all_contained = True  # #14: cleared if any timed-out worker could not be stopped
    _uncontained_results: list[
        MutantResult
    ] = []  # named in the result by _containment_lost
    mem_budget = _resolve_budget(mem_budget_mb)
    # THE BASELINE IS WHAT MAKES THE BUDGET ABOUT THIS RUN (W#21). Captured before the loop:
    # `ru_maxrss` is a process LIFETIME peak and never falls, so an absolute comparison meant one
    # earlier spike left every later low-budget run in a long-lived MCP process reading as
    # exhausted before it allocated anything.
    mem_baseline = _mem_baseline()
    total_m = len(mutants)
    # Isolated mode routes each mutant through a killable worker PROCESS (the gateable execution
    # mode, #19) instead of the in-process `evaluate_mutant`; `in_process` (the default) stays the
    # fast path. The worker is threaded through the loop so it can be recycled on a hang or a reached
    # cap; its context — session root, relative target file, qualname, recycle cap — is fixed for the
    # whole function. Root comes from the session ContextVar the baseline tracer already used, so the
    # worker's cwd matches the measured collection rather than a re-derived guess.
    _iso_worker: IsolatedMutantWorker | None = None
    _iso_ctx: tuple[str, str, str, int, int | None] | None = None
    _cause_box: list[Any] = [None]  # the holder scan, once per function (#18)
    _mem_cut = False
    _mem_enforced = False
    if isolated:
        import os

        from Wesker.ci import _PROJECT_ROOT

        _iso_ctx = (
            _PROJECT_ROOT.get() or os.getcwd(),
            source_path or "",
            qualname or "",
            _ISOLATED_WORKER_RECYCLE,
            # The worker's address-space cap (W#21). Opt-in: None leaves the worker uncapped
            # (telemetry only). A whole-worker ceiling, so a runaway mutant fails as a catchable
            # MemoryError instead of taking the box down — a hard budget only where the OS accepts it.
            worker_mem_limit_mb * 1024 * 1024 if worker_mem_limit_mb else None,
        )
    # One loop budget for this function's pass (W#27), shared by the main loop and the widen below:
    # each test's original count is measured once and reused by every mutant.
    step_plan = step_plan_from_env()

    try:
        for count, mutant in enumerate(mutants):
            if progress is not None:
                progress(count, total_m, _elapsed(start))
            if budget_ms is not None and _elapsed(start) > budget_ms:
                budget_exhausted = True
                break
            # Memory guard: if this run has crossed the (capacity-derived, user-
            # selectable) RAM budget, stop accumulating and reclaim rather than climb
            # past the ceiling — the guarantee that a profile cannot take over the box.
            if count % 16 == 0 and _over_budget(mem_budget, mem_baseline):
                budget_exhausted = True
                _reclaim()
                break

            # The allowance is derived from the live baseline and — critically — never exceeds the
            # remaining aggregate deadline, so a single mutant cannot overshoot the budget by a full
            # cap (#13). No budget → the cap is the bound.
            remaining_ms = (
                budget_ms - _elapsed(start)
                if budget_ms is not None
                else _unbounded_ceiling_ms(per_mutant_timeout_ms)
            )
            allowance_ms = _machine_allowance(
                baseline_ms, per_mutant_timeout_ms, remaining_ms
            )
            # The list this mutant is evaluated against, kept: a `not_entered` cause is a claim about
            # the tests that actually RAN from it (#18), not about whatever `_tests_for` returns later.
            _scoped = _tests_for(mutant)
            if isolated:
                assert _iso_ctx is not None
                result, _iso_worker, _iso_run = _evaluate_isolated(
                    _iso_worker,
                    mutant,
                    _scoped,
                    _iso_ctx,
                    per_mutant_timeout_ms,
                    step_plan,
                    original_func,
                    full_matrix,
                    cause_of=_wrapper_cause_of(
                        original_func,
                        getattr(func_node, "name", None),
                        qualname,
                        source_path,
                        _cause_box,
                        _scoped,
                        line_cov,
                        _trace_truncated,
                    ),
                )
                if _iso_run is not None:
                    _mem_cut = _mem_cut or _iso_run.memory_cut
                    _mem_enforced = _mem_enforced or _iso_run.mem_enforced
            try:
                if not isolated:
                    result = evaluate_mutant(
                        mutant,
                        _scoped,
                        original_func,
                        timeout_ms=allowance_ms,
                        qualname=qualname,
                        source_path=source_path,
                        step_plan=step_plan,
                        liveness_ceiling_ms=remaining_ms,
                        record_all_killers=full_matrix,
                    )
            except Exception as exc:
                # ONE EXCEPTION to "one bad mutant must never abort the run", and it is not a mutant
                # at all: an ORPHANED execution lock. That lock is process-global and its owner no
                # longer exists, so it is never coming back and EVERY remaining mutant fails the same
                # way. MEASURED 2026-09-10: 14 mutants × a 5s acquire bound = 70s spent re-learning
                # one fact, ending in a floor. The first refusal already decided the run, so it is
                # re-raised for the caller to report ONCE, in seconds. Every other disposition can
                # clear on its own and stays survivable below.
                if (
                    isinstance(exc, ExecutionLockUnavailable)
                    and exc.disposition == "orphaned"
                ):
                    raise
                # A pathological mutant can crash the evaluation harness itself —
                # e.g. self-profiling the engine's own internals, where the mutant
                # replaces the live machinery that runs the profile. One bad mutant
                # must never abort the whole run: record it as an un-evaluable
                # survivor (conservative — never inflates the kill score) and move on.
                cr = results_by_cat.setdefault(
                    mutant.category, CategoryResult(category=mutant.category)
                )
                cr.total += 1
                cr.survived += 1
                survivor_records.append(
                    {
                        "mutant_id": mutant.mutant_id,
                        "mutant": mutant.description,
                        "category": mutant.category.value,
                        "mutated_line": mutant.mutated_line,
                        "polarity": mutant.polarity,
                        "operator": mutant.operator,
                        "mode": mutant.mode,
                        "dimension": mutant.dimension,
                        "change": _mutant_change(mutant),
                        "diff_summary": _mutant_diff(mutant),
                        "error": f"{type(exc).__name__}: {exc}",
                        "elapsed_ms": 0.0,
                    }
                )
                continue

            if not result.contained:
                all_contained = False
                _uncontained_results.append(result)
            cr = results_by_cat.setdefault(
                mutant.category, CategoryResult(category=mutant.category)
            )
            # What is this outcome EVIDENCE OF (#18)? Only a mutant that was built, installed and
            # entered measures the SUITE; anything earlier measures this engine, and belongs
            # outside the denominator rather than on either side of it.
            #
            # `contained=True` is passed deliberately: containment already has an owner in the #14
            # break below (`all_contained` -> non-gateable, coverage_depth "cut"), and routing it
            # through here too would silently move mutants out of a shipped contract's denominator.
            # #18 owns the install/entry phases; W#19 revisits containment.
            disposition = mutant_disposition(
                result.constructed,
                result.installed,
                result.entered,
                True,
                result.killed,
                result.refusal,
                killed_by=result.killed_by,
            )
            if disposition not in SCORED_DISPOSITIONS:
                cr.unscored += 1
                cr.unscored_by[disposition] = cr.unscored_by.get(disposition, 0) + 1
                # WHY, by name (#18): from the tests that ran and what holds the original.
                _record, _holders = _named_unscored_record(
                    result,
                    disposition,
                    _scoped,
                    line_cov,
                    _trace_truncated,
                    _holders,
                    lambda: _original_holders(
                        original_func,
                        getattr(func_node, "name", None),
                        qualname,
                        source_path,
                    ),
                )
                unscored_records.append(_record)
                if result.refusal or disposition in NO_VERDICT_DISPOSITIONS:
                    # Still an OPEN OBLIGATION for the widen (#28): an unknown it traces may kill this
                    # mutant outright, as the full run over A∪B would — stopping the widen because the
                    # only open mutants are refused would make seed+expand disagree with that run.
                    _survivor_mutants[mutant.mutant_id] = mutant
                    _refused_open[mutant.mutant_id] = disposition
            elif result.killed:
                cr.total += 1
                cr.killed += 1
                if result.killed_by == "assertion":
                    cr.killed_by_assertion += 1
                elif result.killed_by == "exception":
                    # Its own counter, never folded into assertion: `value_killed` needs it to
                    # count, and a reader needs to still see WHICH contract pinned the mutant.
                    cr.killed_by_exception += 1
                elif result.killed_by == "crash":
                    cr.killed_by_crash += 1
                if result.test_name:
                    kill_matrix.setdefault(mutant.description, []).append(
                        result.test_name
                    )
                if full_matrix:
                    _note_relation_row(
                        mutant,
                        result,
                        _scoped,
                        relation_rows,
                        relation_incomplete,
                        relation_seen,
                        relation_mutants,
                    )
                # Carry diff_summary on EVERY kill: a crash kill is a value-survivor
                # (see ProfilingResult.value_survivor_records) and needs the diff for a
                # value-distinguishing witness search downstream.
                killed_records.append(
                    {
                        "mutant_id": mutant.mutant_id,
                        "mutant": mutant.description,
                        "category": mutant.category.value,
                        "mutated_line": mutant.mutated_line,
                        "polarity": mutant.polarity,
                        "operator": mutant.operator,
                        "mode": mutant.mode,
                        "dimension": mutant.dimension,
                        "change": _mutant_change(mutant),
                        "killed_by": result.killed_by,
                        "test": result.test_name,
                        "diff_summary": _mutant_diff(mutant),
                        "elapsed_ms": round(result.elapsed_ms, 1),
                    }
                )
                if value_search_standing(result.killed_by) == "open":
                    # A crash kill never ends the value search (B-classes, ruling 7): the widen
                    # still runs every test it adds against this mutant.
                    _crash_open[mutant.mutant_id] = (
                        mutant,
                        _ran_test_ids(_scoped, result),
                    )
            else:
                cr.total += 1
                cr.survived += 1
                survivor_records.append(
                    {
                        "mutant_id": mutant.mutant_id,
                        "mutant": mutant.description,
                        "category": mutant.category.value,
                        "mutated_line": mutant.mutated_line,
                        "polarity": mutant.polarity,
                        "operator": mutant.operator,
                        "mode": mutant.mode,
                        "dimension": mutant.dimension,
                        "change": _mutant_change(mutant),
                        "diff_summary": _mutant_diff(mutant),
                        "elapsed_ms": round(result.elapsed_ms, 1),
                    }
                )
                # A survivor of the seed: the target-first widen pass may kill it with an unknown test the seed
                # never traced. (Profiling runs no equivalence check, so every else-branch mutant is a
                # plain survivor eligible for the widen.)
                _survivor_mutants[mutant.mutant_id] = mutant

            # #14 (reopened): an uncontained worker (abandon could not stop it) is STILL ALIVE — burning
            # a core and able to perturb every later mutant's timing. This mutant's result is kept
            # (partial evidence), but stop NOW rather than measure more against a compromised process:
            # `all_contained` already forces non-gateable, and coverage_depth becomes "cut" below.
            if not result.contained:
                break
            # #13 (reopened): the aggregate deadline is checked AFTER evaluation too. The pre-loop check
            # catches an overrun only before the NEXT iteration, and the FINAL mutant has none — so a run
            # whose last mutant crossed the wall would otherwise stay budget_exhausted=False /
            # coverage_depth="profiled" / gateable. Mark it cut here so the overrun is honestly non-gateable.
            if budget_ms is not None and _elapsed(start) > budget_ms:
                budget_exhausted = True
                break

    finally:
        if _iso_worker is not None:
            _iso_worker.close()
    if progress is not None:
        progress(total_m, total_m, _elapsed(start))

    # ── LAZY WIDENING (target-first) ───────────────────────────────────────────────────────
    # The loop ran against the SEEDED baseline (candidate tests only). Before conceding a survivor,
    # widen with `widen_tests` and re-evaluate the survivors against it. `seed(A)+expand(B)` is
    # byte-identical to a full trace over `A∪B`, so a survivor can only move survivor->killed here
    # (the differential oracle pins it). in_process only — the seed/fork model is the fast path and
    # the isolated worker is already closed. On an expand degrade the holder invalidates, so the
    # re-derived scope rebuilds the FULL baseline — never a seed-only false survivor.
    #
    # The widen ALSO fires when a target line is not yet covered by the seed (closeout, line axis):
    # a mutant-less executable line reached only by an UNKNOWN test would otherwise read as a false
    # line gap. One `expand` traces every unknown the DRIVER handed over, so a single fire completes BOTH the kill matrix
    # (survivors re-evaluated) and the line-coverage denominator, matching a full run on each axis.
    _covered_lines = {ln for lines in line_cov.values() for ln in lines}
    _lines_incomplete = bool(
        scope_tests and exec_lines and not set(exec_lines).issubset(_covered_lines)
    )
    _widen_holder = _SESSION_BASELINE.get()
    from Wesker.ci import callable_test_id

    # ── ITEM-INCREMENTAL WIDEN (target-first / #15 C) ───────────────────────────────────────────
    # Trace the routed unknowns ONE micro-batch at a time in the order the caller handed them (a
    # stratum order — most-likely reacher first), re-evaluating the open obligations after each and
    # STOPPING the instant they discharge. `next_routing_action` is the pinned stop rule: the
    # low-stratum unknowns are never traced once every survivor is killed and every line is covered.
    # `seed(A)+expand(b1)+expand(b2)…` composes to a full trace over A∪(traced b) — expand splices
    # additively — so the DISPOSITION equals the full-baseline disposition over whatever was traced
    # (the differential oracle pins it); early-stop only skips UNNEEDED tests, never a verdict. A
    # budget cut mid-widen is `unresolved` (non-gateable via `budget_exhausted`), never a false gap;
    # a true gap is declared only once that applicable list is exhausted (the driver
    # decides which strata to hand over — Detective: `caller_reaches` only, the rest disclosed as not
    # consulted — so the gap is sound relative to its APPLICABLE set, never a claim about the suite). Batch of 1 gives the tightest
    # early-stop and the least exposure to a single hanging integration test (#19-adjacent).
    _remaining_widen = (
        list(widen_tests)
        if (
            widen_tests
            and not isolated
            and not budget_exhausted
            and all_contained
            and _widen_holder is not None
            and (budget_ms is None or _elapsed(start) <= budget_ms)
        )
        else []
    )
    while (
        next_routing_action(
            # A crash-killed mutant is an open obligation too (B-classes, ruling 7).
            has_open_obligations=bool(_survivor_mutants)
            or bool(_crash_open)
            or _lines_incomplete,
            has_remaining_items=bool(_remaining_widen),
            containment_lost=budget_exhausted or not all_contained,
        )
        == "trace_next"
    ):
        if budget_ms is not None and _elapsed(start) > budget_ms:
            budget_exhausted = True
            break
        _batch, _remaining_widen = _remaining_widen[:1], _remaining_widen[1:]
        # `_remaining_widen` is non-empty only when the holder is non-None (they are set together
        # above), so this narrowing always holds; the assert states the invariant for reader and ty.
        assert _widen_holder is not None
        # Persistence is held back per micro-batch and flushed ONCE after the loop (O(n), not O(n²)).
        _widen_holder.expand(_batch, persist=False)
        # The widen runs tests and can cross the aggregate deadline even with NO survivors to enter
        # the loop below (line-only closeout). Consume that elapsed signal here; a cut unknown
        # partition is unresolved and can never remain gateable (#15 closeout #6).
        if budget_ms is not None and _elapsed(start) > budget_ms:
            budget_exhausted = True
        _wt: set[str] = set()
        _wu: set[str] = set()
        _wa: dict[str, list[tuple[int, int]]] = {}
        _tests_for, line_cov, exec_lines, failing = _build_test_scope(
            func_node,
            test_functions,
            original_func,
            scope_tests,
            None,
            qualname,
            trace_budget_s,
            _wt,
            trace_progress,
            trace_session_budget_s,
            _wu,
            _wa,
            unscreened_out=_unscreened,
        )
        _trace_truncated |= _wt
        _baseline_uncontained |= _wu
        _arc_cov.update(_wa)
        # Recompute the line obligation against the widened basis, so the next `next_routing_action`
        # sees this batch's coverage — a line-only widen ends the moment every executable line is hit.
        _covered_lines = {ln for lines in line_cov.values() for ln in lines}
        _lines_incomplete = bool(
            scope_tests and exec_lines and not set(exec_lines).issubset(_covered_lines)
        )
        for _mid, _mutant in list(_survivor_mutants.items()):
            if not all_contained:
                break
            if budget_ms is not None and _elapsed(start) > budget_ms:
                # A cut widen leaves some survivors NOT re-evaluated against the unknowns
                # (closeout #6): a negative gap is only valid once every APPLICABLE unknown the
                # driver handed over is resolved, so mark the run exhausted — non-gateable, never a
                # false gap or a synthesis target.
                budget_exhausted = True
                break
            _remaining_ms = (
                budget_ms - _elapsed(start)
                if budget_ms is not None
                else _unbounded_ceiling_ms(per_mutant_timeout_ms)
            )
            _res = evaluate_mutant(
                _mutant,
                _tests_for(_mutant),
                original_func,
                timeout_ms=_machine_allowance(
                    baseline_ms, per_mutant_timeout_ms, _remaining_ms
                ),
                qualname=qualname,
                source_path=source_path,
                step_plan=step_plan,
                liveness_ceiling_ms=_remaining_ms,
                record_all_killers=full_matrix,
            )
            if not _res.contained:
                all_contained = False
                _uncontained_results.append(_res)
            if not _res.killed:
                _disp = mutant_disposition(
                    _res.constructed,
                    _res.installed,
                    _res.entered,
                    True,
                    _res.killed,
                    _res.refusal,
                    killed_by=_res.killed_by,
                )
                if _disp not in SCORED_DISPOSITIONS:
                    # The widened set holds a test that could not be measured here (#28), so this
                    # is no longer a survivor: over A∪B the full run names it by its refusal, and
                    # seed+expand must agree with the full run. Out of the denominator — but still
                    # an OPEN obligation: a later batch may trace the unknown that kills it.
                    _cr = results_by_cat.setdefault(
                        _mutant.category, CategoryResult(category=_mutant.category)
                    )
                    _previous = _refused_open.get(_mid)
                    if _previous is None:
                        _cr.total -= 1
                        _cr.survived -= 1
                        _cr.unscored += 1
                    elif _previous != _disp:
                        _left = _cr.unscored_by.get(_previous, 0) - 1
                        if _left > 0:
                            _cr.unscored_by[_previous] = _left
                        else:
                            _cr.unscored_by.pop(_previous, None)
                    if _previous != _disp:
                        _cr.unscored_by[_disp] = _cr.unscored_by.get(_disp, 0) + 1
                    survivor_records[:] = [
                        r for r in survivor_records if r["mutant_id"] != _mid
                    ]
                    unscored_records[:] = [
                        r for r in unscored_records if r["mutant_id"] != _mid
                    ]
                    _record, _holders = _named_unscored_record(
                        _res,
                        _disp,
                        _tests_for(_mutant),
                        line_cov,
                        _trace_truncated,
                        _holders,
                        lambda: _original_holders(
                            original_func,
                            getattr(func_node, "name", None),
                            qualname,
                            source_path,
                        ),
                    )
                    unscored_records.append(_record)
                    _refused_open[_mid] = _disp
                continue
            # Prune the now-killed mutant so the incremental obligation check and the next micro-batch
            # no longer see it as open — the run-once widen never needed to, as it re-evaluated the
            # whole survivor set exactly once.
            del _survivor_mutants[_mid]
            # Move survivor -> killed on its category (inline aggregation): `total` stays, survived--,
            # killed++, and the kill-reason counter `value_killed`/the report read. Then move the
            # record and credit the killer.
            _cr = results_by_cat.setdefault(
                _mutant.category, CategoryResult(category=_mutant.category)
            )
            _was_refused = _refused_open.pop(_mid, None)
            if _was_refused is not None:
                # Refused until now (#28) and killed by a widened test: back into the denominator
                # as the survivor it was accounted as before the refusal, so the move below is the
                # same survivor -> killed move every other widen kill makes.
                _cr.unscored -= 1
                _left = _cr.unscored_by.get(_was_refused, 0) - 1
                if _left > 0:
                    _cr.unscored_by[_was_refused] = _left
                else:
                    _cr.unscored_by.pop(_was_refused, None)
                _cr.total += 1
                _cr.survived += 1
                unscored_records[:] = [
                    r for r in unscored_records if r["mutant_id"] != _mid
                ]
            _cr.survived -= 1
            _cr.killed += 1
            if _res.killed_by == "assertion":
                _cr.killed_by_assertion += 1
            elif _res.killed_by == "exception":
                _cr.killed_by_exception += 1
            elif _res.killed_by == "crash":
                _cr.killed_by_crash += 1
            survivor_records[:] = [
                r for r in survivor_records if r["mutant_id"] != _mid
            ]
            if _res.test_name:
                kill_matrix.setdefault(_mutant.description, []).append(_res.test_name)
            if full_matrix:
                _note_relation_row(
                    _mutant,
                    _res,
                    _tests_for(_mutant),
                    relation_rows,
                    relation_incomplete,
                    relation_seen,
                    relation_mutants,
                )
            killed_records.append(
                {
                    "mutant_id": _mutant.mutant_id,
                    "mutant": _mutant.description,
                    "category": _mutant.category.value,
                    "mutated_line": _mutant.mutated_line,
                    "polarity": _mutant.polarity,
                    "operator": _mutant.operator,
                    "mode": _mutant.mode,
                    "dimension": _mutant.dimension,
                    "change": _mutant_change(_mutant),
                    "killed_by": _res.killed_by,
                    "test": _res.test_name,
                    "diff_summary": _mutant_diff(_mutant),
                    "elapsed_ms": round(_res.elapsed_ms, 1),
                }
            )
            if value_search_standing(_res.killed_by) == "open":
                # Killed by a crash: recorded, and the value search goes on (ruling 7).
                _crash_open[_mid] = (
                    _mutant,
                    _ran_test_ids(_tests_for(_mutant), _res),
                )
        # B-classes, ruling 7: each crash-killed mutant meets the tests this batch brought into its
        # scope, and only a value kill settles it. Its crash kill stands whatever these tests do, so
        # a no-verdict or passing result here changes nothing but the relation row's cells.
        for _mid, (_mutant, _ran) in list(_crash_open.items()):
            if not all_contained:
                break
            if budget_ms is not None and _elapsed(start) > budget_ms:
                budget_exhausted = True
                break
            _extra = [t for t in _tests_for(_mutant) if callable_test_id(t) not in _ran]
            if not _extra:
                continue
            _remaining_ms = (
                budget_ms - _elapsed(start)
                if budget_ms is not None
                else _unbounded_ceiling_ms(per_mutant_timeout_ms)
            )
            _res = evaluate_mutant(
                _mutant,
                _extra,
                original_func,
                timeout_ms=_machine_allowance(
                    baseline_ms, per_mutant_timeout_ms, _remaining_ms
                ),
                qualname=qualname,
                source_path=source_path,
                step_plan=step_plan,
                liveness_ceiling_ms=_remaining_ms,
                record_all_killers=full_matrix,
            )
            _ran |= _ran_test_ids(_extra, _res)
            if not _res.contained:
                all_contained = False
                _uncontained_results.append(_res)
                break
            _description = _mutant.description
            if full_matrix and _description in relation_rows:
                # The cells these tests measured join the row, as `_complete_relation_rows` joins them.
                for _test_id, _reason in _res.killer_reasons.items():
                    relation_rows[_description][_test_id] = stronger_kill_reason(
                        relation_rows[_description].get(_test_id), _reason
                    )
                relation_seen[_description] |= {callable_test_id(t) for t in _extra}
                if _res.killer_scan != "complete":
                    relation_incomplete.add(_description)
            if value_search_standing(_res.killed_by) != "settled":
                continue
            # Crash -> value kill on its category: `killed` and `total` stand, the reason moves.
            _cr = results_by_cat[_mutant.category]
            _cr.killed_by_crash -= 1
            if _res.killed_by == "assertion":
                _cr.killed_by_assertion += 1
            else:
                _cr.killed_by_exception += 1
            _upgrade_killed_record(killed_records, _mid, _res)
            if _res.test_name:
                kill_matrix[_description] = [_res.test_name]
            del _crash_open[_mid]

    # The widen traced tests the main loop never saw. A mutant it killed from the seed was evaluated
    # against the seed only, so its row would miss a widened test that also kills it: complete each row
    # over the tests now in scope (Detective #145), so the relation is the one a full run over the
    # traced set measures. A no-op when nothing was traced, and never run on a cut or uncontained run.
    if full_matrix and not isolated and not budget_exhausted and all_contained:
        all_contained, budget_exhausted = _complete_relation_rows(
            relation_rows,
            relation_incomplete,
            relation_seen,
            relation_mutants,
            _tests_for,
            original_func,
            qualname,
            source_path,
            step_plan,
            baseline_ms,
            per_mutant_timeout_ms,
            budget_ms,
            start,
            _uncontained_results,
        )

    # Persist the widen's observations ONCE, here — not once per micro-batch. Each per-step save
    # rewrote the whole cache (json.dump + fsync): ~96 ms at 1,600 cells, ~5 minutes of a 42-minute
    # run. Runs on every exit from the loop, cut included; a run killed mid-widen loses only this
    # widen's cells, never a prior run's. Routing evidence for a SIBLING is what is written here.
    if _widen_holder is not None:
        _widen_holder.flush()
    # A survivor whose fallback held back unscreened pool tests names them (#31): "survived" here
    # means "survived the SCREENED tests", and the remainder is unknown, never "no test".
    _carry_unscreened(survivor_records, _unscreened)

    per_cat = list(results_by_cat.values())
    total = sum(cr.total for cr in per_cat)
    killed = sum(cr.killed for cr in per_cat)
    survived = total - killed

    # Who may not discharge a line obligation (#17). Read from the SAME baseline
    # `_build_test_scope` resolved, so the proof view and the scoping view disagree only where
    # they are meant to. Without a live session the per-function pass computed `failing` and
    # `_trace_truncated` directly and those are the whole story.
    _sb = session_baseline()
    # The TYPED outcomes (#17): `inert_ids`/`failing` cannot see a skipped or expected-failure test —
    # both return normally — so every test whose typed outcome is not `passed` is barred too, in
    # BOTH views below. Without it, an xfail test's reach closed a line in `admissible_line_coverage`.
    _typed = dict(_sb.outcomes or {}) if _sb is not None else _scope_outcomes
    _reach = dict(_sb.incomplete_reach) if _sb is not None else _scope_reach
    _not_green = {tid for tid, outcome in _typed.items() if outcome != "passed"}
    # `uncontained` belongs here too (#D4 repair 4, §4.6): an unstoppable worker's trace may still be
    # running and mutating state, so its coverage cannot discharge a line obligation — the same
    # exclusion `admissible_line_coverage` already applies. It is TEST IDS (`trace_suite` adds
    # `callable_test_id(t)` on a containment failure), the same space as `inert_ids`/`truncated`/
    # `replayed`. Disposition-exact: an uncontained result is non-gateable anyway, so this only makes
    # the coverage view honest BEFORE the refuse. The per-function fallback has no per-test containment
    # set, so it stays as it was.
    _barred = sorted(
        (_sb.inert_ids | _not_green | _sb.truncated | _sb.replayed | _sb.uncontained)
        if _sb is not None
        else (set(failing) | _not_green | set(_trace_truncated))
    )
    # `all_contained` tracks the MUTATION loop. A worker the BASELINE trace could not stop is
    # the same condition one phase earlier, and it was invisible here (#19): the run reported
    # gateable while a runaway from the trace was still executing in the process, perturbing
    # every mutant timing that followed. Containment is absorbing — one failure anywhere in the
    # measurement invalidates the whole of it.
    # `_baseline_uncontained` now carries every pre-mutation source — the session baseline this
    # line used to read directly, the per-function inert probe, and #13's sizing pass — because
    # reading ONE of them is how the other two stayed invisible.
    _contained = all_contained and not _baseline_uncontained
    # Read ONCE per result, next to the gate that consumes it (#58): the live collection's
    # own answer about module identity, not a reconstruction of it.
    # Read the collection identity the SESSION BASELINE captured under scope (#58): a live read here
    # would find `_LAST_MANIFEST` overwritten to scope 0 by the per-mutant discoveries and report
    # `unobserved`. Fall back to a live read only when there is no session baseline (a standalone
    # profile outside a live session), where the direct answer is the only one available.
    # Read session identity from the session ContextVar (#5), never from the (mutable) baseline — a
    # per-function fork or a widen splice would drop a baseline copy. Fall back to a direct live read
    # ONLY for a standalone profile outside a live session (where no session identity was captured).
    _ident = session_identity()
    if _ident is None:
        _ident = _live_collection_identity()
    _identity_standing, _identity_conflicts, _identity_basis = _ident

    # Fast-mode SHAPE gate (#19): the in_process mode contains a runaway only by asking a thread to
    # stop, so it is gateable only over HERMETIC covering tests; a subprocess/thread/signal/
    # custom-collector shape it cannot contain refuses the whole scope. The isolated mode kills a
    # whole process, so shape is irrelevant there — it is "n/a" and always passes the gate. Computed
    # once over the discovered tests from the shape stamped at collection (an inline/legacy callable
    # carries no stamp and reads hermetic — those paths have no shape signal to refuse on).
    _shape_hazards: list[dict[str, Any]] = []
    if isolated:
        _fast_mode = "n/a"
        _fast_shape_ok = True
    else:
        _fast_mode = scope_fast_mode_standing(
            [fast_mode_standing(**callable_shape_hazards(t)) for t in test_functions]
        )
        _fast_shape_ok = _fast_mode == "hermetic"
        if not _fast_shape_ok:
            from Wesker.ci import callable_test_id
            from Wesker.isolation import callable_shape_records

            for t in test_functions:
                tid = callable_test_id(t)
                _shape_hazards.extend(callable_shape_records(t, test_id=tid))

    # Repeated-fresh-baseline nondeterminism check (#19), OPT-IN. Two baselines from matched fresh
    # ISOLATED state, compared on outcome AND covered lines: an unrepeatable baseline cannot ground a
    # gateable verdict. Isolated only — the in_process fast path shares an interpreter, so "fresh
    # state" is not available and the check is meaningless there. Default off: a second full baseline
    # doubles that cost, and only a proof-facing run needs it.
    _determinism = "unchecked"
    if isolated and check_determinism:
        import os

        from Wesker.ci import _PROJECT_ROOT, callable_test_id

        _dnodes = [tid for t in test_functions if "::" in (tid := callable_test_id(t))]
        _dtarget = source_path or ""
        if _dnodes and _dtarget:
            _droot = _PROJECT_ROOT.get() or os.getcwd()
            _dtimeout = _isolated_wall_s(per_mutant_timeout_ms, 0.0)
            _la, _oa, _ca = run_baseline_traced_isolated(
                _droot, _dnodes, _dtarget, _dtimeout
            )
            _lb, _ob, _cb = run_baseline_traced_isolated(
                _droot, _dnodes, _dtarget, _dtimeout
            )
            # A run that could not be contained is not a trustworthy baseline either.
            _determinism = (
                baseline_determinism(_la, _oa, _lb, _ob)
                if (_ca and _cb)
                else "nondeterministic"
            )
    _determinism_ok = _determinism != "nondeterministic"

    # W#21 memory standing: "cut" when a mutant hit the worker's address-space cap (already
    # non-gateable through that mutant's `contained=False`), else the HONEST enforcement capability —
    # "enforced" only where the OS accepted the cap, "telemetry_only" otherwise, so a run over an
    # unenforced limit is never described as memory-guaranteed. "n/a" on the in_process path.
    if not isolated:
        _memory_standing = "n/a"
    elif _mem_cut:
        _memory_standing = "cut"
    else:
        _memory_standing = memory_enforcement_standing(_mem_enforced)

    # The per-TestId outcome-qualified ledger (#17), from the SAME failed/truncated sets `_barred`
    # is built from, so the typed view and the derived `admissible_line_coverage` cannot disagree.
    # Containment is measurement-wide (absorbing), so it is stamped on every item. (The converged
    # entry point emits no per-TestId line data, so it carries no ledger — nothing is lost there.)
    _failed_ids = (_sb.inert_ids if _sb is not None else set(failing)) | _not_green
    _truncated_ids = _sb.truncated if _sb is not None else set(_trace_truncated)
    # Reach REPLAYED from the cache (#20): kept out of the admissible proof basis — a source-keyed
    # cache hit is routing, not a trace observed this session. Empty without a live session.
    _replayed_ids = _sb.replayed if _sb is not None else set()
    _evidence = build_trace_ledger(
        line_cov,
        _failed_ids,
        _truncated_ids,
        _contained,
        arc_coverage=_arc_cov,
        replayed_ids=_replayed_ids,
        outcomes=_typed,
        incomplete_reach=_reach,
    )

    # The candidate-operator policy census (#22), a first-class field on every profile so what the
    # policy withheld and WHY is auditable per run. Derived from the SAME `category_census` the
    # category filter is (`filter.filter_categories`), so the census and the tested set cannot
    # disagree. Local import: `filter` imports `MutationCategory` from this module.
    from Wesker.filter import category_census

    _operator_census = category_census(func_node, is_pure)

    return ProfilingResult(
        function_key=func_key,
        categories_tested=len(per_cat),
        total_mutants=total,
        total_killed=killed,
        total_survived=survived,
        survival_rate=survived / total if total > 0 else 0.0,
        per_category=per_cat,
        kill_matrix=kill_matrix,
        static_subsumed=static_subsumed,
        kill_relation={
            mutant: dict(sorted(relation_rows[mutant].items()))
            for mutant in sorted(relation_rows)
        }
        if full_matrix
        else {},
        kill_relation_standing=kill_relation_standing(
            full_matrix,
            budget_exhausted or not all_contained or bool(_baseline_uncontained),
            len({record["mutant"] for record in killed_records}),
            len(relation_rows),
            len(relation_incomplete),
        ),
        survivor_records=survivor_records,
        killed_records=killed_records,
        unscored_records=unscored_records,
        budget_exhausted=budget_exhausted,
        is_gateable=_measurement_gateable(
            # `nested_measurement` (#28) beside the three #18 named: a mutant whose only possible
            # killer could not be measured here is unmeasured, and a verdict over it is a floor.
            not unscored_records,
            _contained,
            not budget_exhausted,
            _identity_standing != "ambiguous",
            _fast_shape_ok,
            _determinism_ok,
        ),
        collection_conflicts=_identity_conflicts,
        proof_basis=_identity_basis,
        # A cut is a RUN that stopped short — budget overrun OR an uncontained worker (#13/#14),
        # from the mutation loop OR the baseline trace (#19): the depth must not read "profiled"
        # when the run stopped short or ran against a live abandoned worker. A per-mutant outcome
        # (`diverged`, `undetermined`, #27) is not a cut: every mutant was evaluated, and the
        # unscored record already names the ones that reached no verdict. Marking the depth "cut"
        # for them told every consumer the universe was never measured (Detective #80), while
        # is_gateable stays False through the unscored records either way.
        coverage_depth="cut" if budget_exhausted or not _contained else "profiled",
        # Which execution mode measured this (#19): `isolated` ran each mutant in a killable worker
        # PROCESS — containment is a real guarantee — while `in_process` shares the interpreter and
        # can only ASK a runaway thread to stop. `execution_mode_standing` (4c) turns this into a
        # gateability tier; Detective #60 consumes it.
        execution_mode="isolated" if isolated else "in_process",
        # The NAMED fast-mode shape standing (#19): why an in_process result is (not) gateable — a
        # "refuse_<hazard>" is the explicit refusal the issue asks for, "n/a" under isolated.
        fast_mode=_fast_mode,
        shape_hazards=tuple(_shape_hazards),
        # W#21: "cut" when a mutant hit the worker's memory cap (non-gateable), else the honest
        # enforced/telemetry capability, "n/a" in-process.
        memory_standing=_memory_standing,
        # The repeated-fresh-baseline determinism standing (#19): "nondeterministic" here is why an
        # otherwise-complete run is not gateable; "unchecked" when the opt-in did not run.
        determinism=_determinism,
        elapsed_ms=_elapsed(start),
        line_coverage=line_cov,
        admissible_line_coverage=_admissible_coverage(line_cov, _barred),
        trace_evidence=_evidence,
        executable_lines=exec_lines,
        failing_tests=failing,
        tests_discovered=len(test_functions),
        operator_census=_operator_census,
        trace_truncated=sorted(_trace_truncated),
        shared_arguments=_shared_arguments(test_functions),
        containment_lost=_containment_lost(_baseline_uncontained, _uncontained_results),
    )


# ── Universe Estimation ──────────────────────────────────────────


def estimate_universe_size(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    categories: set[MutationCategory],
    observed: frozenset[str] | None = None,
) -> int:
    """Count total possible mutation targets without generating mutants.

    Cheap (AST walk only, no compilation or test execution). Used to
    report sampling coverage: tested/killed out of universe_size.

    ``observed`` (μ⁻ Fork 2) threads the observed codomain type into the OUTPUT count, so the
    reported universe matches the type-conditional perturbations generation will produce; None
    (the static census default) counts only the always-applicable Fork-1 OUTPUT sub-modes.
    """
    return sum(_count_targets(func_node, cat, observed) for cat in categories)


def coverage_floor(
    target_counts: tuple[int, ...],
    max_per_category: int,
    passes: int,
) -> float:
    """Provable LOWER BOUND on behavioral-dimension coverage for a greedy run.

    Each entry of ``target_counts`` is one category's mutant universe — an
    independent maximum-coverage problem. With budget ``max_per_category`` = k
    over ``passes`` = N, greedy selection takes ``min(target, N*k)`` mutants per
    category by marginal behavioral-dimension coverage. Two regimes follow:

    * A category whose universe fits the budget (``target <= N*k``, or
      ``k == 0`` = comprehensive) is covered **exhaustively** → 1.0.
    * A larger one is covered to ``>= 1 - (1/e)**N`` of its optimally-coverable
      dimensions: the per-pick optimality-gap contraction ``g_{i+1} <= (1-1/k)
      g_i`` (greedy_coverage_bound.lean) compounds to ``<= e**-N`` after the
      ``N*k`` picks accrued across passes.

    The result is the universe-weighted mean of those per-category guarantees —
    the fraction of the DOF space the greedy run provably reaches. It is a
    *floor*: the measured kill rate meets or beats it. Deterministic, no I/O.
    """
    universe = sum(target_counts)
    if universe == 0:
        return 1.0
    exhaustive = max_per_category <= 0
    per_pass_floor = 1.0 - (1.0 / math.e) ** passes if passes > 0 else 0.0
    covered = 0.0
    for target in target_counts:
        if target <= 0:
            continue
        selected = target if exhaustive else min(target, passes * max_per_category)
        covered += target if selected >= target else target * per_pass_floor
    return covered / universe


def greedy_coverage_guarantee(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    categories: set[MutationCategory],
    max_per_category: int,
    passes: int,
) -> float:
    """Coverage floor (see :func:`coverage_floor`) over a function's categories.

    Reuses the same per-category target counts as :func:`estimate_universe_size`
    so the guarantee's denominator matches the reported DOF universe exactly.
    """
    counts = tuple(_count_targets(func_node, cat) for cat in categories)
    return coverage_floor(counts, max_per_category, passes)


# ── Equivalence Detection ────────────────────────────────────────


def boundary_input_rows(n_params: int) -> list[tuple]:
    """The argument rows the equivalence probe runs a survivor and its original on (pure — pinned).

    One parameter: the scalar grid ``0, 1, -1, 2, -2``, ``0.0, 1.0, -1.0, 0.5``, ``True``, ``False``.
    Two: every pair drawn from ``0, 1, -1, 0.0, 1.0`` (25 rows, equal and unequal operands both).

    Three or more: the uniform rows ``(v, v, …)`` for each of ``0, 1, -1, 0.0, 1.0``, PLUS the rotations
    of ``0, 1, -1, 2, -2``, in which every position holds a different value. The rotations are the fix.
    Before them every row repeated ONE value across all positions, so no row could tell two argument
    positions apart: ``pow(a, c)`` and its SWAP mutant ``pow(c, a)`` agreed on every row, the mutant read
    "likely equivalent", and it left the effective kill rate — the repeated-value blind spot the 1.1.0
    policy change closed on the generation side, still open on the equivalence side. The uniform rows
    stay because a BOUNDARY mutant (``a < c`` → ``a <= c``) is distinguished only where operands are
    equal. With up to five arguments (the SWAP budget's own bound) every pair of positions differs in
    some row; beyond five, positions five apart share values.

    ``n_params <= 0`` is the zero-argument call.
    """
    if n_params <= 0:
        return [()]

    int_vals = [0, 1, -1, 2, -2]
    float_vals = [0.0, 1.0, -1.0, 0.5]
    bool_vals = [True, False]

    if n_params == 1:
        return [(v,) for v in int_vals + float_vals + bool_vals]

    base = int_vals[:3] + float_vals[:2]
    if n_params == 2:
        return [(a, b) for a in base for b in base]

    uniform = [tuple(v for _ in range(n_params)) for v in base]
    rotated = [
        tuple(int_vals[(i + j) % len(int_vals)] for j in range(n_params))
        for i in range(len(int_vals))
    ]
    return uniform + rotated


def _generate_boundary_inputs(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple]:
    """The equivalence probe's argument rows for ``func_node``: :func:`boundary_input_rows` over its
    positional parameter count, not counting a leading ``self`` / ``cls`` (no receiver is synthesized)."""
    n_params = len(func_node.args.args)
    if n_params > 0 and func_node.args.args[0].arg in ("self", "cls"):
        n_params -= 1
    return boundary_input_rows(n_params)


def form_b_equivalence(outcomes: list[str]) -> str:
    """The Form-B (runtime-wrapper) μ⁻ equivalence verdict over per-boundary-input outcomes (§18 Q3, pure
    — pinned). Form A resolves equivalence by COMPILING the perturbation-as-mutant (Prop. 11.5); a Form-B
    perturbation is a runtime ``wrapper_factory`` with no compilable mutant, so :func:`check_equivalent`
    cannot see it and it needs this negative mirror. Each outcome is ``match`` (the wrapper is
    indistinguishable from the original on that input), ``differ`` (a witness distinguishes them), or
    ``raised`` (the original raised — no codomain evidence). The two non-equivalent reasons are DISTINCT and
    must not fuse — a distinguished perturbation is a real μ⁻ kill, an all-raised one is simply unmeasured:

    * ``distinguished``        — ANY input differs: the perturbation is a real kill, NOT equivalent.
    * ``no_evidence``          — no ``differ`` but no ``match`` either (every input raised): equivalence
                                 unclaimable.
    * ``candidate_equivalent`` — at least one ``match`` and no ``differ``: a runtime candidate-equivalent,
                                 the Form-B mirror of :func:`check_equivalent`'s ``successful_comparisons
                                 > 0`` rule. Named a candidate (B-classes): an agreement on the inputs
                                 tried is an unsuccessful search for a difference, never a proof, so it
                                 carries `tce.WARRANT_FORM_B_PROBE`. This code was ``equivalent``.
    """
    if "differ" in outcomes:
        return "distinguished"
    if "match" not in outcomes:
        return "no_evidence"
    return "candidate_equivalent"


def _speculative_call(
    fn: Callable[..., Any],
    args: tuple,
    arm: _StepArm,
    records: tuple[list[str], ...],
) -> tuple[Any, Exception | None, bool]:
    """One call of an equivalence check on an invented input: ``(result, exception, refused)`` (W#29).

    The call runs under its loop budget (W#27) inside the caller's armed windows: `contain_writes` and
    `contain_speculation`, whose records are ``records``. ``refused`` is True when either refused an
    effect during THIS call, whether the refusal propagated or the call swallowed it: a record grew. A
    budget stop is neither a result nor an exception; the caller reads it from ``arm``.
    """
    from Wesker.monitoring import StepBudgetExceeded

    before = sum(len(record) for record in records)
    result: Any = None
    exc: Exception | None = None
    try:
        with arm:
            result = fn(*args)
    except StepBudgetExceeded:
        pass
    except (SpeculativeEffectRefused, WriteOutsideAuthority):
        return None, None, True
    except MemoryError:
        # The window's address-space bound (or the machine's) stopped an allocation: the input is
        # REFUSED for this function, never an exception to compare. Two functions that both ran out
        # of memory did not "raise the same type", and one that ran out where the other did not is
        # not a difference a test could pin.
        return None, None, True
    # BLE001: the compared functions raise whatever they raise; the exception is the observation
    except Exception as e:  # noqa: BLE001
        exc = e
    return result, exc, sum(len(record) for record in records) > before


def _check_equivalent_wrapper(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    mutant: Mutant,
) -> bool:
    """Form-B (runtime-wrapper) equivalence — the negative mirror of :func:`check_equivalent` for a μ⁻
    perturbation with NO compilable mutant (§18 Q3). Compiles the ORIGINAL, builds the wrapper
    (``mutant.wrapper_factory(original)``), runs BOTH on the same boundary inputs, and compares the
    observable codomain — the materialized yield sequence (capped by :data:`_GENERATOR_MATERIALIZE_CAP`,
    the same cap the wrapper uses). Equivalent iff the wrapper is indistinguishable from the original on
    every boundary input with at least one real comparison (:func:`form_b_equivalence`): a generator that
    yields nothing on those inputs makes truncate/drop/duplicate a no-op — a runtime candidate-equivalent.
    Skips methods, exactly as :func:`check_equivalent` does (no synthesizable receiver)."""
    if mutant.wrapper_factory is None:
        return False  # not a Form-B mutant; caller should not have routed here
    if func_node.args.args and func_node.args.args[0].arg in ("self", "cls"):
        return False
    try:
        orig_mod = ast.Module(body=[func_node], type_ignores=[])  # type: ignore[list-item]
        ast.fix_missing_locations(orig_mod)
        orig_ns: dict[str, Any] = {}
        exec(compile(orig_mod, "<original>", "exec"), orig_ns)  # noqa: S102
        orig_fn = orig_ns.get(func_node.name)
        if orig_fn is None:
            return False
        wrapped = mutant.wrapper_factory(orig_fn)
        outcomes: list[str] = []
        from Wesker.monitoring import (
            STEP_BUDGET_FACTOR,
            STEP_BUDGET_FLOOR,
            STEP_PROBE_CAP,
            StepBudgetExceeded,
            step_cap,
        )

        # W#27: the generator body runs during materialization, on this thread, with no wall bound;
        # a loop budget keeps an invented input from hanging the run. A stopped run is NO codomain
        # evidence ("raised") — never "differ", which would score a budget stop as a μ⁻ kill.
        orig_codes = _step_codes_of(orig_fn)
        # W#29: invented inputs, run in the measuring process. A refused effect, raised or swallowed,
        # is no evidence of equivalence (see `check_equivalent`).
        with contain_writes() as blocked, contain_speculation() as refused:
            for args in _generate_boundary_inputs(func_node):
                orig_arm = _StepArm(orig_codes, STEP_PROBE_CAP)
                pert_arm = _StepArm((), None)
                try:
                    with orig_arm:
                        orig_items = list(
                            itertools.islice(orig_fn(*args), _GENERATOR_MATERIALIZE_CAP)
                        )
                    pert_arm = _StepArm(
                        orig_codes,
                        step_cap(
                            orig_arm.iterations, STEP_BUDGET_FACTOR, STEP_BUDGET_FLOOR
                        )
                        if orig_arm.counted
                        else STEP_PROBE_CAP,
                    )
                    with pert_arm:
                        # +2 so a duplicate-last perturbation's extra element is observed, not clipped by the cap.
                        pert_items = list(
                            itertools.islice(
                                wrapped(*args), _GENERATOR_MATERIALIZE_CAP + 2
                            )
                        )
                except StepBudgetExceeded:
                    outcomes.append("raised")
                    continue
                except (SpeculativeEffectRefused, WriteOutsideAuthority, MemoryError):
                    return False
                # BLE001: the original raised on this input; no codomain evidence
                except Exception:  # noqa: BLE001
                    outcomes.append("raised")
                    continue
                if orig_arm.stopped or pert_arm.stopped:
                    outcomes.append("raised")
                    continue
                outcomes.append("match" if pert_items == orig_items else "differ")
        if blocked or refused:
            return False
        return form_b_equivalence(outcomes) == "candidate_equivalent"
    # BLE001: a non-generator or un-compilable original is conservatively NOT equivalent
    except Exception:  # noqa: BLE001
        return False


def equivalence_probe_standing(isolated: bool, memory_cut: bool) -> str:
    """Whether the engine may run a survivor-or-cut mutant itself to look for equivalence (#45, pure — pinned).

      "probe"               run the boundary inputs (the mutant is bounded by the caller's window)
      "refused_memory_cut"  the isolated worker already stopped THIS mutant at its address-space cap:
                            running it again in the measuring process, which has no such cap, is the
                            unbounded execution the cap exists to prevent. The mutant keeps the
                            worker's `cut` disposition; it is not equivalent and not a survivor.

    ``memory_cut`` only means something for an isolated run (an in-process mutant has no worker to
    have been cut by), so it cannot refuse a probe of one.
    """
    if isolated and memory_cut:
        return "refused_memory_cut"
    return "probe"


def check_equivalent(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    mutant: Mutant,
    mem_limit_mb: int | None = None,
) -> bool:
    """:func:`_probe_equivalence` with the measuring process bounded to ``mem_limit_mb`` of growth.

    ``mem_limit_mb`` is the isolated run's worker cap (#45): the probe runs the original and the
    mutant HERE, on inputs this engine invented, and a mutant that allocates without bound would
    otherwise be uncapped in the one process whose loss ends the run. An allocation past the bound is
    a refusal (``False``: never equivalent), exactly as a refused write is. ``None`` leaves the
    process as it was, which is the in-process mode's standing: memory is unbounded there and says so.
    """
    with bounded_address_space(mem_limit_mb * 1024 * 1024 if mem_limit_mb else None):
        return _probe_equivalence(func_node, mutant)


def _probe_equivalence(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    mutant: Mutant,
) -> bool:
    """Check if a surviving mutant is semantically equivalent.

    Compiles both original and mutated functions, runs them on boundary
    inputs, and compares outputs. If all outputs match, the mutant is
    likely equivalent — no test can distinguish them.

    Skips methods (self/cls parameter) since we cannot synthesize a
    meaningful instance for boundary testing.
    """
    # μ⁻ Form B (§18 Q3): a runtime-wrapper perturbation has no compilable mutant, so route it to the
    # runtime mirror rather than compile a synthetic marker (which would except → a false NOT-equivalent).
    if mutant.wrapper_factory is not None:
        return _check_equivalent_wrapper(func_node, mutant)
    # Methods: can't provide meaningful self — skip equivalence check
    if func_node.args.args and func_node.args.args[0].arg in ("self", "cls"):
        return False

    try:
        orig_mod = ast.Module(body=[func_node], type_ignores=[])  # type: ignore[list-item]
        ast.fix_missing_locations(orig_mod)
        orig_code = compile(orig_mod, "<original>", "exec")
        orig_ns: dict[str, Any] = {}
        exec(orig_code, orig_ns)  # noqa: S102

        mut_mod = _mutant_module(mutant.mutated_node)
        ast.fix_missing_locations(mut_mod)
        mut_code = compile(mut_mod, "<mutant>", "exec")
        mut_ns: dict[str, Any] = {}
        exec(mut_code, mut_ns)  # noqa: S102

        func_name = func_node.name
        orig_fn = orig_ns.get(func_name)
        mut_fn = mut_ns.get(func_name)

        if orig_fn is None or mut_fn is None:
            return False

        from Wesker.monitoring import (
            STEP_BUDGET_FACTOR,
            STEP_BUDGET_FLOOR,
            STEP_PROBE_CAP,
            step_cap,
        )

        boundary_inputs = _generate_boundary_inputs(func_node)
        successful_comparisons = 0
        # W#27: both calls run under a loop budget. These inputs are synthesized, so nothing
        # guarantees either function terminates on them, and these calls run on the caller's own
        # thread with no wall bound at all — an unbudgeted runaway here hung the whole run.
        orig_codes = _step_codes_of(orig_fn)
        mut_codes = _step_codes_of(mut_fn)

        # W#29: these calls run on inputs this engine INVENTED, in the measuring process, so nothing
        # they do to it may land: `_apply_mem_limit`'s original set RLIMIT_AS=(1, 1) here, and no
        # thread could start afterwards. A refused effect, raised or swallowed, is no evidence of
        # equivalence: an effectful function is not one to compare by running it.
        with contain_writes() as blocked, contain_speculation() as refused:
            records = (blocked, refused)
            for args in boundary_inputs:
                orig_arm = _StepArm(orig_codes, STEP_PROBE_CAP)
                orig_result, orig_exc, orig_refused = _speculative_call(
                    orig_fn, args, orig_arm, records
                )
                if orig_refused:
                    return False
                if orig_arm.stopped:
                    # The original did not finish this invented input inside the probe budget: the
                    # input says nothing either way, exactly like an input both functions reject.
                    continue
                mut_arm = _StepArm(
                    mut_codes,
                    step_cap(orig_arm.iterations, STEP_BUDGET_FACTOR, STEP_BUDGET_FLOOR)
                    if orig_arm.counted
                    else STEP_PROBE_CAP,
                )
                mut_result, mut_exc, mut_refused = _speculative_call(
                    mut_fn, args, mut_arm, records
                )
                if mut_refused or mut_arm.stopped:
                    # Where the original finished, the mutant ran past its budget (budget-relative,
                    # not a proof of nontermination) or tried an effect the original did not: never
                    # evidence of equivalence.
                    return False

                # One raises and the other doesn't → NOT equivalent
                if (orig_exc is None) != (mut_exc is None):
                    return False
                # Both returned values → compare
                if orig_exc is None:
                    if orig_result != mut_result:
                        return False
                    successful_comparisons += 1
                # Both raised → check exception type matches
                elif type(orig_exc) is not type(mut_exc):
                    return False

        # Only declare equivalent if we got at least one real comparison.
        # If ALL inputs raised, we have no evidence of equivalence.
        return successful_comparisons > 0

    # BLE001: compiling and running the pair executes user code; any failure is no
    # evidence of equivalence
    except Exception:  # noqa: BLE001
        return False


# ── Multi-Pass Convergence ───────────────────────────────────────


def converged_coverage_depth(
    budget_exhausted: bool,
    contained: bool,
    evaluated: int,
    universe: int,
    passes: int,
) -> str:
    """How much of the mutant universe a converged run measured (W#27, pure — pinned).

    * ``cut``       — the RUN stopped short: the budget overran, a worker could not be contained
      (#13/#14). A mutant the worker's memory cap stopped (W#45) is NOT a cut of the run: it is one
      mutant with no verdict, evaluated and named like `diverged`. An invalid measurement, never a
      sample, so the codebase rollup and the CI gate drop it rather than count it.
    * ``profiled``  — every universe mutant was EVALUATED.
    * ``converged`` — a sample deepened over several passes.
    * ``sampled``   — a single-pass sample.

    ``evaluated`` counts scored AND unscored mutants. A mutant that reached no verdict (`diverged`,
    `undetermined`, `not_entered`, ...) was still evaluated, and its unscored record names why;
    comparing only the SCORED count against the universe read every such run as a sample, and the
    per-mutant outcomes #27 added were folded into "cut" — a universe Detective then reported as
    "cut before it was measured" beside "every operator-universe mutant tested" (Detective #80).
    """
    if budget_exhausted or not contained:
        return "cut"
    if evaluated >= universe > 0:
        return "profiled"
    if passes > 1:
        return "converged"
    return "sampled"


@_measurement_boundary
def run_function_converged(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    func_key: str,
    categories: set[MutationCategory],
    test_functions: list[Callable[..., None]],
    original_func: Callable[..., Any] | None,  # kept for API symmetry
    budget_ms: float = 5000,
    max_per_category: int | None = None,
    per_mutant_timeout_ms: float = 500,
    passes: int = 1,
    category_order: list[MutationCategory] | None = None,
    full_matrix: bool = False,
    source_path: str | None = None,
    scope_tests: bool = True,
    trace_budget_s: float | None = DEFAULT_TRACE_BUDGET_S,
    trace_progress: Callable[[int, int, float], None] | None = None,
    trace_session_budget_s: float | None = DEFAULT_TRACE_SESSION_BUDGET_S,
    widen_tests: list[Callable[..., None]] | None = None,
    isolated: bool = False,
    worker_mem_limit_mb: int | None = None,
) -> ProfilingResult:
    """Multi-pass convergence with integrated equivalence detection.

    ``scope_tests`` defaults to True: test-impact selection is the intended design,
    not an optimisation bolted on. Only a test that EXECUTES the mutated line can
    distinguish the mutant; the rest behave identically under the mutation, so
    running them buys nothing. ``test_scoped_and_unscoped_verdicts_agree`` pins that
    the two produce the SAME verdict against a suite that kills everything — scoping
    is verdict-exact, which is what makes it free.

    This default was False for a period, preserving an older path's behaviour, and
    that was doing real damage on both axes:

    ACCURACY. Measured on prism/economics.py::analyze (identical 130-mutant set):
    unscoped credited 130 kills, 107 of them to ``test_nudge_contains_tool_count`` —
    a test in another module that never references ``analyze`` and fails identically
    on the UNMUTATED original. A test that cannot distinguish anything was credited
    with killing everything. ``trace_line_coverage`` correctly records 0 covered
    lines for it, so scoping drops it; the unscoped number was simply inflated.

    COST, and it dominated the reports. ``evaluate_mutant`` returns on the FIRST
    assertion kill but scans the WHOLE set before conceding a survivor — so unscoped,
    every would-be survivor pays for the entire suite. Against ``per_mutant_timeout_ms``
    (500ms, sized for a scoped handful) that is not a budget any real suite can meet:
    profiling Detective (306 tests) turned 1093 of 1305 unspecified dimensions into
    TIMEOUTS, and ModelAtlas (1000 tests) 2602 of 2801 — with ZERO true survivors.
    Those runs measured suite speed, not specification. Scoped, the same work is a
    handful of tests per mutant and the 500ms budget is generous (1.8s vs 33.6s above).

    A remaining defect is upstream of this flag and unaffected by it: a test that
    fails identically on the unmutated original must never be credited with a kill,
    whatever the reason it fails. ``failing_on_baseline`` only counts
    ``AssertionError``, so a missing-fixture ``TypeError`` slips past it. Scoping
    happens to drop such tests when their coverage is empty, but that is a side
    effect, not the fix.

    Returns ``ProfilingResult`` with full kill matrix, survivor/killed
    records, and gateability — compatible with downstream consumers
    (gap classifiers, convergence engines, cross-channel gates).

    ``max_per_category=None`` (the default) is DOF mode: each category's budget
    is the function's own :func:`dimension_budget`, so a SINGLE pass covers every
    behavioral dimension exactly once — full DOF coverage at the fewest mutants
    that can achieve it. Additional passes then deepen WITHIN already-covered
    dimensions (a second mutant per dimension, a third, …), which buys kill
    evidence but no new DOF; hence ``passes=1`` by default. A positive
    ``max_per_category`` pins an explicit per-pass budget instead, and each pass p
    takes the next window of the greedy order, extending the coverage prefix
    rather than re-rolling a random subset. Surviving mutants are checked for
    semantic equivalence via boundary input evaluation.

    When ``category_order`` is provided (from Layer 2 predictive priors),
    mutants are generated in priority order within each pass. If budget
    runs out mid-pass, high-prior categories have already been tested.

    Coverage depth:
      - "profiled" if all possible mutants were tested
      - "converged" if passes > 1
      - "sampled" otherwise
    """
    start = time.monotonic()
    _baseline_cost_before = baseline_build_seconds()
    universe = estimate_universe_size(func_node, categories)
    dof_total = dof_universe(func_node, categories)
    qualname = (
        func_key.split("::", 1)[1]
        if "::" in func_key
        else getattr(func_node, "name", None)
    )
    # func_key = 'rel/path.py::Qualname' — the (project-relative) source path callers know but do not
    # pass to evaluate_mutant (original_func is stubbed by some callers, so its co_filename is useless).
    # An EXPLICIT source_path wins: this line used to overwrite the parameter unconditionally, so a
    # caller that passed one had it silently discarded — two individually-correct commits (the param,
    # then the derivation) colliding where they met. No caller passes it today, which is exactly why
    # it went unnoticed; the next one would have debugged the wrong thing.
    source_path = source_path or (
        func_key.split("::", 1)[0] if "::" in func_key else None
    )

    # Test-impact scoping (shared with run_function_profiling — one implementation, so
    # the two paths cannot drift on soundness). Engages only when ``original_func`` is a
    # real callable to trace against; callers that stub it get the full test set, which
    # is always sound, just slower.
    _trace_truncated: set[str] = set()
    _baseline_uncontained: set[str] = set()
    # Each fallback-routed mutant's typed-unknown remainder (#31) — see `run_function_profiling`.
    _unscreened: dict[str, dict[str, Any]] = {}
    _tests_for, line_cov, exec_lines, _failing = _build_test_scope(
        func_node,
        test_functions,
        original_func,
        scope_tests,
        None,
        qualname,
        trace_budget_s,
        _trace_truncated,
        trace_progress,
        trace_session_budget_s,
        _baseline_uncontained,
        unscreened_out=_unscreened,
    )
    # The session baseline is built once, by whichever function is profiled first (W#29): that cost is
    # the session's, not this function's, so it is not charged to this function's budget or reported as
    # its elapsed time.
    start += baseline_build_seconds() - _baseline_cost_before
    # Before the mutation loop: re-observe this function's covering tests fresh (same seam as the
    # profiling path), so a warm run's replayed reach is promoted back to admissible (#20). If it
    # spliced, RE-DERIVE the scope from the freshened basis with FRESH containers (see the profiling
    # path for why the pre-freshen locals must not be reused).
    if _freshen_proof_covering(test_functions, line_cov, exec_lines, scope_tests):
        _trace_truncated = set()
        _baseline_uncontained = set()
        _tests_for, line_cov, exec_lines, _failing = _build_test_scope(
            func_node,
            test_functions,
            original_func,
            scope_tests,
            None,
            qualname,
            trace_budget_s,
            _trace_truncated,
            trace_progress,
            trace_session_budget_s,
            _baseline_uncontained,
            unscreened_out=_unscreened,
        )

    seen: dict[str, MutantResult] = {}
    kill_matrix: dict[str, list[str]] = {}
    survivor_records: list[dict] = []
    killed_records: list[dict] = []
    # The scoped list each not-entered mutant ran against (#18), for its cause at aggregation.
    _unentered_scope: dict[str, list[Callable[..., None]]] = {}
    # The Mutant OBJECTS of the true survivors (not equivalents), for the target-first widen pass to
    # re-evaluate against unknowns. Keyed by id so the widen can drop one as it moves to killed.
    _survivor_mutants: dict[str, Mutant] = {}
    # Crash-killed mutants whose search for a VALUE killer is still open (B-classes, ruling 7), each
    # with the test ids already run against it: the widen runs only the tests it adds.
    _crash_open: dict[str, tuple[Mutant, set[str]]] = {}
    uncontained_stop = (
        False  # #14: set when a worker could not be stopped — halt all remaining passes
    )
    from Wesker.ci import callable_test_id
    from Wesker.tce import compute_node_key

    _orig_tce_key = compute_node_key(func_node)

    _iso_worker: IsolatedMutantWorker | None = None
    _cause_box: list[Any] = [None]  # the holder scan, once per function (#18)
    _iso_run: IsolatedRun | None = None
    _iso_ctx = None
    _mem_cut = False
    _mem_enforced = False
    if isolated:
        import os

        from Wesker.ci import _PROJECT_ROOT

        _iso_ctx = (
            _PROJECT_ROOT.get() or os.getcwd(),
            source_path or "",
            qualname or "",
            _ISOLATED_WORKER_RECYCLE,
            worker_mem_limit_mb * 1024 * 1024 if worker_mem_limit_mb else None,
        )
    # One loop budget for this function across every pass and the widen (W#27): each test's
    # original count is measured once and reused by every mutant.
    step_plan = step_plan_from_env()
    # The statically subsumed set (Task W) is decided over the union of the unique mutants the passes
    # generate: each pass regenerates the function under its own pass index, and a mutant the budget
    # never reaches is still part of the function's structure. Collected here, read after the loop.
    _generated_universe: dict[str, Mutant] = {}

    try:
        for pass_idx in range(passes):
            if _elapsed(start) > budget_ms:
                break
            mutants = generate_mutants(
                func_node,
                categories,
                max_per_category=max_per_category,
                pass_index=pass_idx,
                category_order=category_order,
            )
            for mutant in mutants:
                _generated_universe.setdefault(mutant.mutant_id, mutant)
                if mutant.mutant_id in seen:
                    continue
                if _elapsed(start) > budget_ms:
                    break

                # Only the tests that EXECUTE this mutant's line can kill it; the rest
                # behave identically under the mutation, so running them is pure cost.
                scoped = _tests_for(mutant)
                # Full-matrix mode runs every test, so budget for the whole suite (~50ms/test)
                # rather than the first-killer per-mutant cap.
                _cap_ms = (
                    max(per_mutant_timeout_ms, 50.0 * len(scoped))
                    if full_matrix
                    else per_mutant_timeout_ms
                )
                # …and the cap NEVER exceeds the remaining aggregate deadline, exactly as the
                # exhaustive path does it (#13). This loop checked the budget before each mutant and
                # then handed `evaluate_mutant` the flat cap, so one mutant could overrun the entire
                # remaining wall. Measured on the same function and suite: this path's elapsed time
                # was INVARIANT to the budget (25ms -> 525ms, 150ms -> 524ms) while the exhaustive
                # path tracked it (25ms -> 40ms, 150ms -> 165ms). #13 reached the exhaustive path
                # only — and this is the one `ci.profile_function` -> `profile_file` ->
                # `profile_codebase` -> the GitHub Action actually runs.
                _remaining_ms = budget_ms - _elapsed(start)
                if isolated:
                    assert _iso_ctx is not None
                    result, _iso_worker, _iso_run = _evaluate_isolated(
                        _iso_worker,
                        mutant,
                        scoped,
                        _iso_ctx,
                        _cap_ms,
                        step_plan,
                        original_func,
                        cause_of=_wrapper_cause_of(
                            original_func,
                            getattr(func_node, "name", None),
                            qualname,
                            source_path,
                            _cause_box,
                            scoped,
                            line_cov,
                            _trace_truncated,
                        ),
                    )
                    if _iso_run is not None:
                        _mem_cut = _mem_cut or _iso_run.memory_cut
                        _mem_enforced = _mem_enforced or _iso_run.mem_enforced
                else:
                    result = evaluate_mutant(
                        mutant,
                        scoped,
                        original_func,  # type: ignore[arg-type]
                        timeout_ms=_machine_allowance(None, _cap_ms, _remaining_ms),
                        qualname=qualname,
                        record_all_killers=full_matrix,
                        source_path=source_path,
                        step_plan=step_plan,
                        liveness_ceiling_ms=_remaining_ms,
                    )
                if result.entered is False:
                    # Kept for the cause (#18): which tests RAN is a prefix of THIS list, and the widen
                    # rebuilds `_tests_for` before the aggregation below reads the result.
                    _unentered_scope[mutant.mutant_id] = scoped

                # Integrated equivalence: check survivors immediately
                if not result.killed and result.killed_by not in NO_VERDICT_KILLED_BY:
                    # TCE first (#24): a pure function of two code objects — no execution, no test
                    # run — and SOUND, since identical bytecode cannot behave differently. It is
                    # both cheaper than the boundary probes and strictly stronger, so it decides
                    # before they run. A miss falls through and costs nothing; different bytecode
                    # is not evidence of inequivalence, so the probes still get their turn.
                    # A Form B mutant's `mutated_node` is a marker, not its behaviour (the wrapper
                    # is built at runtime), so bytecode identity can say nothing about it: only a
                    # compiled mutant can carry the proof's warrant (B-classes).
                    _warrant = (
                        WARRANT_BYTECODE
                        if mutant.wrapper_factory is None
                        and nodes_equivalent(
                            func_node, mutant.mutated_node, original_key=_orig_tce_key
                        )
                        else ""
                    )
                    _probe = equivalence_probe_standing(
                        isolated, bool(_iso_run is not None and _iso_run.memory_cut)
                    )
                    if (
                        not _warrant
                        and _probe == "probe"
                        and check_equivalent(
                            func_node,
                            mutant,
                            worker_mem_limit_mb if isolated else None,
                        )
                    ):
                        # A probe agreement carries ITS warrant (B-classes), never "": a record
                        # without one could not be told from a proof, and was counted as one.
                        _warrant = (
                            WARRANT_FORM_B_PROBE
                            if mutant.wrapper_factory is not None
                            else WARRANT_BOUNDARY_PROBE
                        )
                    if _warrant:
                        # Preserve every execution fact, including future fields (#18/#28).
                        # Reconstructing a partial record here previously erased phase metadata.
                        result = replace(
                            result, equivalent=True, equivalence_warrant=_warrant
                        )

                seen[mutant.mutant_id] = result

                # Build kill matrix and records for downstream consumers.
                # ``mutated_line`` and ``dimension`` are what let a survivor be reported AT the
                # source line it lives on, naming the behavior no test pins — an editor annotation
                # or a SARIF result, rather than a count. Both are carried verbatim from the
                # mutant; ``mutated_line`` is None when the mutator could not report a position.
                record = {
                    "mutant_id": mutant.mutant_id,
                    "mutant": mutant.description,
                    "category": mutant.category.value,
                    "mutated_line": mutant.mutated_line,
                    "polarity": mutant.polarity,
                    "operator": mutant.operator,
                    "mode": mutant.mode,
                    "dimension": mutant.dimension,
                    "change": _mutant_change(mutant),
                    "diff_summary": _mutant_diff(mutant),
                    "elapsed_ms": round(result.elapsed_ms, 1),
                    "killed_by": result.killed_by,
                    "disposition": mutant_disposition(
                        result.constructed,
                        result.installed,
                        result.entered,
                        result.contained,
                        result.killed,
                        result.refusal,
                        killed_by=result.killed_by,
                    ),
                }
                if not result.killed:
                    record["reach"] = survivor_reach(result.tests_run)
                if result.killed:
                    record["killed_by"] = result.killed_by
                    record["test"] = result.test_name
                    killed_records.append(record)
                    # First-killer mode records the single killer; full-matrix mode
                    # records every test that kills this mutant (the per-test
                    # attribution a greedy-convergence analysis needs).
                    if full_matrix and result.killed_by_tests:
                        kill_matrix.setdefault(mutant.description, []).extend(
                            result.killed_by_tests
                        )
                    elif result.test_name:
                        kill_matrix.setdefault(mutant.description, []).append(
                            result.test_name
                        )
                    if value_search_standing(result.killed_by) == "open":
                        # A crash kill never ends the value search (B-classes, ruling 7): the
                        # widen still runs every test it adds against this mutant.
                        _crash_open[mutant.mutant_id] = (
                            mutant,
                            _ran_test_ids(scoped, result),
                        )
                elif result.refusal:
                    # Neither killed nor survived (#28): no survivor record, which every survivor
                    # reader (SARIF, annotations, the witness search) would report as an unpinned
                    # behaviour. The aggregation below names it in `unscored_records` instead. Still an
                    # open obligation for the widen: an unknown may kill it, as the full run would.
                    _survivor_mutants[mutant.mutant_id] = mutant
                elif result.equivalent:
                    # The warrant and its class travel on the record (B-classes); `equivalent`
                    # on a record means PROVEN, as it does on every count.
                    _class = equivalence_class(result.equivalence_warrant)
                    record["equivalence"] = _class
                    record["equivalence_warrant"] = result.equivalence_warrant
                    if _class == "proven_equivalent":
                        record["equivalent"] = True
                    survivor_records.append(record)
                    # A seed-declared CANDIDATE may be a FALSE equivalent (target-first):
                    # `check_equivalent` ran against a mutant with an EMPTY seed covering set, so its
                    # boundary inputs never exercised a branch an unknown test reaches. The widen
                    # re-evaluates it too — a truly equivalent mutant stays a survivor (no test kills
                    # it); a false one is killed, matching a full run that scoped it to that test and
                    # never reached the equivalence check. A PROVEN equivalent is never re-opened
                    # (B-classes, ruling 6): identical code cannot be killed, and re-opening it let a
                    # later no-verdict result overwrite the proof.
                    if _class != "proven_equivalent":
                        _survivor_mutants[mutant.mutant_id] = mutant
                else:
                    survivor_records.append(record)
                    # A true survivor: the widen may kill it with an unknown test the seed never traced.
                    _survivor_mutants[mutant.mutant_id] = mutant

                # #14 (reopened): an uncontained worker (abandon could not stop it) is STILL ALIVE —
                # burning a core and able to perturb every later mutant's timing. Keep THIS mutant's
                # result (partial evidence), but stop NOW rather than measure more against a compromised
                # process — and, because this path loops over passes, halt the OUTER loop too. The
                # exhaustive path already breaks here; converged must not keep spawning workers alongside
                # a runaway. `all_contained` (below) already forces the run non-gateable / depth="cut".
                if not result.contained:
                    uncontained_stop = True
                    break

            if uncontained_stop:
                break

        # ── LAZY WIDENING (target-first) ───────────────────────────────────────────────────────
        # The loop above ran against the SEEDED baseline (candidate tests only, when the caller seeded
        # the holder). A surviving mutant may be killed by an UNKNOWN test the seed never traced, so
        # before conceding a survivor, widen the baseline with `widen_tests` and re-evaluate ONLY the
        # true survivors against it. `seed(A) + expand(B)` is byte-identical to a full trace over
        # `A∪B` (LazySessionBaseline.expand), so a survivor can only move survivor->killed here, never
        # the reverse — the final verdict equals the full-suite verdict (the differential oracle pins
        # this). `test_functions` already contains the unknowns, so they become runnable once their
        # coverage enters `line_cov`; equivalents are excluded (no test kills them), and a killed mutant
        # is already resolved. If `expand` degrades (a partial build failed) it invalidates the holder,
        # so the re-derived scope below rebuilds the FULL baseline — still a complete basis, never a
        # seed-only false survivor.
        _widen_holder = _SESSION_BASELINE.get()
        # ── ITEM-INCREMENTAL WIDEN (target-first / #15 C) — see run_function_profiling for the full rationale.
        # Converged's obligation is `_survivor_mutants`, which already carries the PROVISIONALLY-EQUIVALENT
        # mutants re-added above: an empty/partial seed can misclassify a mutant equivalent, so the widen
        # must re-observe them too — a truly-equivalent one keeps the obligation open (forcing the full
        # traversal that CONFIRMS equivalence), a false one is killed and pruned early. Trace the unknowns
        # one micro-batch at a time in stratum order, stopping the instant every obligation discharges. A
        # containment loss or a budget cut mid-widen ends it as `unresolved` (loop control only —
        # converged's own gateability path is unchanged), never a false gap; a true gap only once the
        # APPLICABLE unknowns — the strata the driver handed over — are exhausted.
        _remaining_widen = (
            list(widen_tests)
            if (
                widen_tests
                and not uncontained_stop
                and _widen_holder is not None
                and _elapsed(start) <= budget_ms
            )
            else []
        )
        _widen_cut = False

        def _widen_eval(
            _mutant: Mutant, _scoped: list[Callable[..., None]]
        ) -> MutantResult:
            """One widen evaluation of ``_mutant`` against ``_scoped``, in this run's execution mode."""
            nonlocal _iso_worker, _mem_cut, _mem_enforced
            _cap_ms = (
                max(per_mutant_timeout_ms, 50.0 * len(_scoped))
                if full_matrix
                else per_mutant_timeout_ms
            )
            _remaining_ms = budget_ms - _elapsed(start)
            if isolated:
                assert _iso_ctx is not None
                _res, _iso_worker, _iso_run = _evaluate_isolated(
                    _iso_worker,
                    _mutant,
                    _scoped,
                    _iso_ctx,
                    _cap_ms,
                    step_plan,
                    original_func,
                    cause_of=_wrapper_cause_of(
                        original_func,
                        getattr(func_node, "name", None),
                        qualname,
                        source_path,
                        _cause_box,
                        _scoped,
                        line_cov,
                        _trace_truncated,
                    ),
                )
                if _iso_run is not None:
                    _mem_cut = _mem_cut or _iso_run.memory_cut
                    _mem_enforced = _mem_enforced or _iso_run.mem_enforced
                return _res
            return evaluate_mutant(
                _mutant,
                _scoped,
                original_func,  # type: ignore[arg-type]
                timeout_ms=_machine_allowance(None, _cap_ms, _remaining_ms),
                qualname=qualname,
                record_all_killers=full_matrix,
                source_path=source_path,
                step_plan=step_plan,
                liveness_ceiling_ms=_remaining_ms,
            )

        while (
            next_routing_action(
                # A crash-killed mutant is an open obligation too (B-classes, ruling 7): its value
                # question stays open until a value kill settles it or the applicable list ends.
                has_open_obligations=bool(_survivor_mutants) or bool(_crash_open),
                has_remaining_items=bool(_remaining_widen),
                containment_lost=uncontained_stop or _widen_cut,
            )
            == "trace_next"
        ):
            if _elapsed(start) > budget_ms:
                _widen_cut = True
                break
            _batch, _remaining_widen = _remaining_widen[:1], _remaining_widen[1:]
            # `_remaining_widen` is non-empty only when the holder is non-None (set together above).
            assert _widen_holder is not None
            # Persistence is held back per micro-batch and flushed ONCE after the loop (O(n), not O(n²)).
            _widen_holder.expand(_batch, persist=False)
            _wt: set[str] = set()
            _wu: set[str] = set()
            _tests_for, line_cov, exec_lines, _failing = _build_test_scope(
                func_node,
                test_functions,
                original_func,
                scope_tests,
                None,
                qualname,
                trace_budget_s,
                _wt,
                trace_progress,
                trace_session_budget_s,
                _wu,
                unscreened_out=_unscreened,
            )
            _trace_truncated |= _wt
            _baseline_uncontained |= _wu
            for _mid, _mutant in list(_survivor_mutants.items()):
                if _elapsed(start) > budget_ms:
                    _widen_cut = True
                    break
                _scoped = _tests_for(_mutant)
                _res = _widen_eval(_mutant, _scoped)
                if not _res.contained:
                    seen[_mid] = _res
                    uncontained_stop = True
                    break
                if not _res.killed and _res.refusal:
                    # The widened set holds a test that could not be measured here (#28): over A∪B the
                    # full run names this mutant by its refusal, not as a survivor. `seen` drives the
                    # aggregation, which keeps it out of the denominator and records it. It stays an
                    # open obligation — a later batch may trace the unknown that kills it outright.
                    seen[_mid] = _res
                    survivor_records[:] = [
                        r for r in survivor_records if r["mutant_id"] != _mid
                    ]
                    continue
                if _res.killed_by in NO_VERDICT_KILLED_BY:
                    seen[_mid] = _res
                    survivor_records[:] = [
                        r for r in survivor_records if r["mutant_id"] != _mid
                    ]
                    continue
                if not _res.killed:
                    continue  # still a survivor after widening — the honest gap
                # Move survivor -> killed across EVERY view. `seen` drives the per-category
                # re-derivation below, so updating it fixes counts and dimensions; the record/matrix
                # views are built inline and must be updated to match it exactly.
                seen[_mid] = _res
                survivor_records[:] = [
                    r for r in survivor_records if r["mutant_id"] != _mid
                ]
                _record = {
                    "mutant_id": _mutant.mutant_id,
                    "mutant": _mutant.description,
                    "category": _mutant.category.value,
                    "mutated_line": _mutant.mutated_line,
                    "polarity": _mutant.polarity,
                    "operator": _mutant.operator,
                    "mode": _mutant.mode,
                    "dimension": _mutant.dimension,
                    "change": _mutant_change(_mutant),
                    "diff_summary": _mutant_diff(_mutant),
                    "elapsed_ms": round(_res.elapsed_ms, 1),
                    "killed_by": _res.killed_by,
                    "test": _res.test_name,
                }
                killed_records.append(_record)
                if full_matrix and _res.killed_by_tests:
                    kill_matrix.setdefault(_mutant.description, []).extend(
                        _res.killed_by_tests
                    )
                elif _res.test_name:
                    kill_matrix.setdefault(_mutant.description, []).append(
                        _res.test_name
                    )
                del _survivor_mutants[_mid]
                if value_search_standing(_res.killed_by) == "open":
                    # Killed by a crash: recorded, and the value search goes on (ruling 7).
                    _crash_open[_mid] = (_mutant, _ran_test_ids(_scoped, _res))
            # B-classes, ruling 7: each crash-killed mutant meets the tests this batch brought into
            # its scope, and only a value kill settles it. Its crash kill stands whatever these
            # tests do, so a no-verdict or passing result here changes nothing.
            for _mid, (_mutant, _ran) in list(_crash_open.items()):
                if uncontained_stop:
                    break
                if _elapsed(start) > budget_ms:
                    _widen_cut = True
                    break
                _extra = [
                    t for t in _tests_for(_mutant) if callable_test_id(t) not in _ran
                ]
                if not _extra:
                    continue
                _res = _widen_eval(_mutant, _extra)
                _ran |= _ran_test_ids(_extra, _res)
                if not _res.contained:
                    # The crash kill stands; the run is no longer contained, and says so.
                    seen[_mid] = replace(
                        seen[_mid],
                        contained=False,
                        uncontained_test=_res.uncontained_test,
                    )
                    uncontained_stop = True
                    break
                if value_search_standing(_res.killed_by) != "settled":
                    continue
                seen[_mid] = _res
                _upgrade_killed_record(killed_records, _mid, _res)
                if full_matrix and _res.killed_by_tests:
                    _held = kill_matrix.setdefault(_mutant.description, [])
                    _held.extend(t for t in _res.killed_by_tests if t not in _held)
                elif _res.test_name:
                    kill_matrix[_mutant.description] = [_res.test_name]
                del _crash_open[_mid]

        # One save for the whole widen — see the same site in `run_function_profiling`.
        if _widen_holder is not None:
            _widen_holder.flush()
        # The same typed-unknown remainder on each survivor as the profiling path (#31).
        _carry_unscreened(survivor_records, _unscreened)

    finally:
        if _iso_worker is not None:
            _iso_worker.close()

    # Aggregate by category
    results_by_cat: dict[MutationCategory, CategoryResult] = {}
    # #14: cleared if any timed-out worker could not be stopped. Seeded from the BASELINE
    # phases, not just the mutation loop — this path read only its own `seen` records, so #19's
    # baseline-containment fix existed on `run_function_profiling` and was absent here, on the
    # path `ci.profile_function` -> `profile_file` -> `profile_codebase` -> the GitHub Action
    # actually runs. A zero-mutant run (`seen` empty) therefore left this True and published a
    # clean badge over a live runaway.
    all_contained = not _baseline_uncontained
    # #28: built from the FINAL `seen`, widen included.
    unscored_records: list[dict] = []
    # What holds the original, scanned ONCE and only if some mutant is not entered (#18).
    _holders: tuple[list[dict[str, str]], str] | None = None
    # Derive both DOF views from the final outcomes, including widening. A seed survivor
    # that becomes unresolved must not retain the earlier seed's covered dimension.
    dims_covered: set[str] = set()
    dims_pinned: set[str] = set()
    for result in seen.values():
        if not result.contained:
            all_contained = False
        cat = result.mutant.category
        cr = results_by_cat.setdefault(cat, CategoryResult(category=cat))
        # Same denominator rule as `run_function_profiling` (#18) — the two loops report the
        # same quantity to the same consumers, so a gate applied to one and not the other is
        # a drift the shared `CategoryResult` cannot express. See that site for why
        # containment is passed as True here rather than routed through the disposition.
        disposition = mutant_disposition(
            result.constructed,
            result.installed,
            result.entered,
            True,
            result.killed,
            result.refusal,
            killed_by=result.killed_by,
        )
        if (
            disposition in SCORED_DISPOSITIONS
            and result.mutant.dimension
            and not _is_dead(result.mutant.dimension)
        ):
            _dimension_key = f"{cat.value}\x00{result.mutant.dimension}"
            dims_covered.add(_dimension_key)
            if result.killed and result.killed_by == "assertion":
                dims_pinned.add(_dimension_key)
        if disposition not in SCORED_DISPOSITIONS:
            survivor_records[:] = [
                r for r in survivor_records if r["mutant_id"] != result.mutant.mutant_id
            ]
            cr.unscored += 1
            cr.unscored_by[disposition] = cr.unscored_by.get(disposition, 0) + 1
            # WHY, by name (#18) — one helper with the profiling path.
            _record, _holders = _named_unscored_record(
                result,
                disposition,
                _unentered_scope.get(result.mutant.mutant_id, []),
                line_cov,
                _trace_truncated,
                _holders,
                lambda: _original_holders(
                    original_func,
                    getattr(func_node, "name", None),
                    qualname,
                    source_path,
                ),
            )
            unscored_records.append(_record)
        elif result.killed:
            cr.total += 1
            cr.killed += 1
            if result.killed_by == "assertion":
                cr.killed_by_assertion += 1
            elif result.killed_by == "exception":
                # Its own counter, never folded into assertion: `value_killed` needs it to
                # count, and a reader needs to still see WHICH contract pinned the mutant.
                cr.killed_by_exception += 1
            elif result.killed_by == "crash":
                cr.killed_by_crash += 1
        elif result.equivalent:
            # KNOWABILITY §10's two classes, counted apart by the one reading of the warrant
            # (B-classes): a proof leaves the kill rate's denominator, a candidate does not.
            cr.total += 1
            cr.survived += 1
            if equivalence_class(result.equivalence_warrant) == "proven_equivalent":
                cr.equivalent += 1
            else:
                cr.candidate_equivalent += 1
        else:
            cr.total += 1
            cr.survived += 1

    per_cat = list(results_by_cat.values())
    total = sum(cr.total for cr in per_cat)
    killed = sum(cr.killed for cr in per_cat)
    equiv = sum(cr.equivalent for cr in per_cat)
    candidates = sum(cr.candidate_equivalent for cr in per_cat)
    survived = total - killed
    budget_exhausted = _elapsed(start) > budget_ms

    # An INVALIDATED run is CUT, never a sample, so the rollup and the CI gate drop it; per-mutant
    # outcomes are counted as evaluated, never as a cut (see `converged_coverage_depth`).
    depth = converged_coverage_depth(
        budget_exhausted,
        all_contained,
        total + sum(cr.unscored for cr in per_cat),
        universe,
        passes,
    )

    # Read ONCE per result, next to the gate that consumes it (#58): the live collection's
    # own answer about module identity, not a reconstruction of it.
    # Read the collection identity the SESSION BASELINE captured under scope (#58): a live read here
    # would find `_LAST_MANIFEST` overwritten to scope 0 by the per-mutant discoveries and report
    # `unobserved`. Fall back to a live read only when there is no session baseline (a standalone
    # profile outside a live session), where the direct answer is the only one available.
    # Read session identity from the session ContextVar (#5), never from the (mutable) baseline — a
    # per-function fork or a widen splice would drop a baseline copy. Fall back to a direct live read
    # ONLY for a standalone profile outside a live session (where no session identity was captured).
    _ident = session_identity()
    if _ident is None:
        _ident = _live_collection_identity()
    _identity_standing, _identity_conflicts, _identity_basis = _ident
    # W#21: "cut" when a mutant hit the worker's memory cap, else the enforced/telemetry
    # capability; "n/a" in-process, where no worker cap exists.
    if not isolated:
        _memory_standing = "n/a"
    elif _mem_cut:
        _memory_standing = "cut"
    else:
        _memory_standing = memory_enforcement_standing(_mem_enforced)

    # Statically subsumed mutants (Task W) over the union of unique generated mutants (see above).
    static_subsumed = static_subsumption(func_node, _generated_universe.values())
    return ProfilingResult(
        function_key=func_key,
        categories_tested=len(per_cat),
        total_mutants=total,
        total_killed=killed,
        total_survived=survived,
        total_equivalent=equiv,
        total_candidate_equivalent=candidates,
        universe_size=universe,
        static_subsumed=static_subsumed,
        survival_rate=survived / total if total > 0 else 0.0,
        dof_total=dof_total,
        dof_covered=len(dims_covered),
        dof_pinned=len(dims_pinned),
        coverage_depth=depth,
        execution_mode="isolated" if isolated else "in_process",
        memory_standing=_memory_standing,
        is_gateable=_measurement_gateable(
            depth == "profiled" and not unscored_records,
            all_contained,
            not budget_exhausted,
            _identity_standing != "ambiguous",
        ),
        collection_conflicts=_identity_conflicts,
        proof_basis=_identity_basis,
        per_category=per_cat,
        kill_matrix=kill_matrix,
        survivor_records=survivor_records,
        killed_records=killed_records,
        unscored_records=unscored_records,
        budget_exhausted=budget_exhausted,
        elapsed_ms=_elapsed(start),
        trace_truncated=sorted(_trace_truncated),
        shared_arguments=_shared_arguments(test_functions),
        containment_lost=_containment_lost(_baseline_uncontained, list(seen.values())),
    )
