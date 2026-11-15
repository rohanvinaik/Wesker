"""KNOWABILITY §10's classes and every rate derived from them, each by ONE derivation (B-classes).

"The honest operational result records observed kills, proven equivalences, and unresolved
candidate-equivalents separately. A certificate modulo those candidates is conditional on their
equivalence." An unsuccessful search never resolves an equivalence; only a proof does. So:

* a kill rate excludes ONLY proven equivalents from its denominator. A candidate stays in it, counted
  as not killed; the rate read as if the candidates were equivalent is printed only NAMED, "modulo N
  candidates", never in place of the honest one;
* a percentage with no denominator is the named standing :data:`NONE_SCORED`, never a number: not 0
  (the rollup's and the merge's old reading), not 100 (the engine's), and not "OK" (metrics').

What each field counts, stated once (the fields keep their names):

* ``kill_pct`` / ``effective_kill_pct``: kills of any kind (assertion, exception and crash) over the
  scored mutants less the proven equivalents (:func:`kill_rate`). A detection rate, not a
  specification rate: a crash kill shows the code ran differently, not what it returned.
* ``value_killed``: assertion and exception kills, the kills that pin a value
  (`engine.CategoryResult.value_killed`).
* ``dof_pinned`` / ``spec_pct``: behavioral dimensions with a mutant killed by an ASSERTION, over the
  function's dimensions (`engine.run_function_converged`'s aggregation).
* ``dof_covered`` / ``dof_pct``: dimensions the selection reached, over the same denominator: a fact
  about the engine, not about the tests.

Zero dependencies beyond :mod:`Wesker.tce`, so the renderers (`sarif`, `action`, `metrics`) can read it
without loading the engine.
"""

from __future__ import annotations

from .tce import equivalence_class

#: The one spelling of "nothing measured": a percentage whose denominator is empty.
NONE_SCORED = "none_scored"

#: The kill reasons that pin a value: a test stated what the function returns (or raises).
VALUE_KILL_REASONS = ("assertion", "exception")


def rate_pct(numerator: int, denominator: int) -> int | str:
    """A percentage, or :data:`NONE_SCORED` when its denominator is empty (B-classes, pure — pinned).

    The ONE empty-denominator reading. Three used to coexist: the engine read an empty denominator as
    100 ("nothing to specify = complete"), the rollup and the merge as 0 (``max(d, 1)``), and the
    per-file row as 100 again whenever every scored mutant was an equivalent. Nothing was measured in
    any of them, and a number says something was.
    """
    if denominator <= 0:
        return NONE_SCORED
    return round(100 * numerator / denominator)


def kill_rate(killed: int, scored: int, proven_equivalent: int) -> int | str:
    """The kill rate: ``killed`` over ``scored`` less the PROVEN equivalents (B-classes, pure — pinned).

    The single derivation the engine (``effective_kill_pct``), the rollup and per-file rows
    (``kill_pct``) and the shard merge all call, so they agree on every input, the empty one
    included. ``killed`` counts kills of any kind; a candidate-equivalent is in ``scored`` and stays
    in the denominator, because a probe that found no difference has not shown there is none.
    """
    return rate_pct(killed, scored - proven_equivalent)


def pct_text(pct: int | str) -> str:
    """A rate as a text surface prints it: ``55%``, or the bare standing (``none_scored``)."""
    return pct if isinstance(pct, str) else f"{pct}%"


def kill_rate_text(killed: int, scored: int, proven: int, candidates: int) -> str:
    """The kill-rate line every text surface prints (B-classes, pure — pinned).

    It shows the denominator ACTUALLY used. The CLI printed ``Kill rate: X% (killed/total)`` with
    ``total_mutants`` while X was computed over the total less every equivalent, so the fraction
    beside the percentage was not the one it was computed from. A candidate exclusion appears only
    named: "modulo N candidates", the reading conditional on their equivalence.
    """
    denominator = scored - proven
    text = (
        f"Kill rate: {pct_text(kill_rate(killed, scored, proven))} ({killed}/{denominator}: "
        f"killed by assertion, exception or crash, over {scored} scored less {proven} proven "
        "equivalent)"
    )
    if candidates > 0:
        modulo = rate_pct(killed, denominator - candidates)
        text += f"; {pct_text(modulo)} modulo {candidates} candidates"
    return text


def survivor_class(killed_by: str, warrant: str, equivalent: bool) -> str:
    """K §10's class of one value-survivor record (B-classes, pure — pinned).

    A value-survivor record is a mutant whose value no test pins: a true survivor, an equivalence of
    either warrant, or a crash kill (`ProfilingResult.value_survivor_records`). SARIF and the Action
    publish each by its class, so a crash kill or a proven equivalent is never "no test distinguishes".

      "value_killed"          an assertion or exception kill: not value-unspecified at all
      "crash_class"           any other kill reason (a crash): the run differed, the value is unpinned
      "proven_equivalent"     the bytecode warrant (`tce.equivalence_class`)
      "candidate_equivalent"  any other warrant, or an equivalence recorded before warrants were
                              serialized (``equivalent`` with no warrant): never promoted to proven
      "survived"              every test still passed, and no equivalence was claimed
    """
    if killed_by in VALUE_KILL_REASONS:
        return "value_killed"
    if killed_by:
        return "crash_class"
    cls = equivalence_class(warrant)
    if cls != "not_equivalent":
        return cls
    return "candidate_equivalent" if equivalent else "survived"


def record_survivor_class(record: dict) -> str:
    """The class a record carries (``survivor_class``), else :func:`survivor_class` over its fields."""
    carried = record.get("survivor_class")
    if carried:
        return str(carried)
    return survivor_class(
        str(record.get("killed_by") or ""),
        str(record.get("equivalence_warrant") or ""),
        bool(record.get("equivalent")),
    )
