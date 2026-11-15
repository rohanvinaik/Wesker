"""Intent: KNOWABILITY §10's three classes, recorded separately everywhere (B-classes; W#53).

THE THEORY (KNOWABILITY §10): "the honest operational result records observed kills, proven
equivalences, and unresolved candidate-equivalents separately. A certificate modulo those candidates is
conditional on their equivalence." An unsuccessful search never resolves an equivalence; only a proof does.

THE DEFECTS, measured on Wesker before this change (Detective build-to-the-thesis, P0 grounding 0.14 and
0.22, task 1.3):
- A probe-only "equivalence" (warrant ``""``) and a Form B agreement were counted exactly like a bytecode
  proof, and the kill rate excluded them all. ``flag(x)``, which returns 1 only at ``x == 12345``, read
  ``Kill rate: 100% (6/10)`` through ``python -m Wesker``; every excluded "equivalent" differs from the
  original at 12345. No record carried the warrant, so no reader could tell proof from candidate.
- An empty denominator read 100 in the engine, 0 in the rollup and the merge, 100 per file when every
  scored mutant was an equivalent, "OK" in metrics, ``verified: True`` over 0 MC/DC conditions, and
  "0% — 0 of 0" beside "Every behavioral dimension is pinned" in the Action.
- SARIF and the Action published every value survivor, proven equivalents and crash kills included, as
  "no test distinguishes", and the Action said "every test still passed" of crash kills.
- MC/DC counted every compiling survivor as an equivalent, covered, and a timeout as a kill.
- A bytecode-proven seed equivalent was re-opened in the widen, where a no-verdict result overwrote it.
- A crash kill ended a mutant's value search: a crash-killed seed mutant never entered the widen, and a
  crash kill in the widen pruned it, so a later value killer never ran (the crash <-> assertion flip).
- W#53: SWAP transposed two identical arguments, generating a mutant identical to its original.

THE RULINGS these tests hold: every equivalence carries its warrant; the kill rate excludes ONLY proven
equivalents and names candidates "modulo N candidates"; one empty-denominator spelling, ``none_scored``;
no crash kill or proven equivalent is published as "no test distinguishes"; MC/DC counts neither a
compiling survivor nor a timeout; a proof is never re-opened; only a value kill settles the search; an
identical mutant is never generated.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys

import pytest

from Wesker import engine
from Wesker.action import _annotate, _conclude, _summary_markdown, _write_outputs
from Wesker.ci import profile_codebase
from Wesker.engine import (
    _SESSION_BASELINE,
    CategoryResult,
    LazySessionBaseline,
    MutantResult,
    MutationCategory,
    ProfilingResult,
    SamplingResult,
    build_session_baseline,
    estimate_universe_size,
    form_b_equivalence,
    generate_mutants,
    run_function_converged,
    run_function_profiling,
    value_search_standing,
)
from Wesker.metrics import _verify_mcdc, _verify_mcdc_single, mcdc_site_outcome
from Wesker.rates import (
    NONE_SCORED,
    kill_rate,
    kill_rate_text,
    rate_pct,
    survivor_class,
)
from Wesker.sarif import CRASH_RULE_ID, to_sarif
from Wesker.shards import merge_reports
from Wesker.swap_plan import swap_plan
from Wesker.tce import (
    WARRANT_BOUNDARY_PROBE,
    WARRANT_BYTECODE,
    WARRANT_FORM_B_PROBE,
    equivalence_class,
)

# ─── ruling 1: every equivalence carries its warrant, and only a proof is proven ──────────────────────


def test_only_the_bytecode_warrant_is_proven():
    assert equivalence_class(WARRANT_BYTECODE) == "proven_equivalent"
    assert equivalence_class(WARRANT_BOUNDARY_PROBE) == "candidate_equivalent"
    assert equivalence_class(WARRANT_FORM_B_PROBE) == "candidate_equivalent"
    # A warrant this engine does not recognise is never promoted by assertion.
    assert equivalence_class("someone_said_so") == "candidate_equivalent"
    assert equivalence_class("") == "not_equivalent"


def test_form_b_names_its_agreement_a_candidate():
    assert form_b_equivalence(["match", "raised"]) == "candidate_equivalent"
    assert "equivalent" not in {
        form_b_equivalence(o) for o in (["match"], ["differ"], ["raised"], [])
    }


def test_a_record_without_a_warrant_is_a_candidate_never_proven():
    # A record serialized before warrants were (`equivalent: True`, no warrant) reads as a candidate.
    assert survivor_class("", "", True) == "candidate_equivalent"
    assert survivor_class("", WARRANT_BYTECODE, True) == "proven_equivalent"
    assert survivor_class("", WARRANT_BOUNDARY_PROBE, False) == "candidate_equivalent"
    assert survivor_class("crash", "", False) == "crash_class"
    assert survivor_class("assertion", "", False) == "value_killed"
    assert survivor_class("", "", False) == "survived"


_FLAG = "def flag(x):\n    return 1 if x == 12345 else 0\n"
_FLAG_TEST = (
    "from flag import flag\n\n\ndef test_flag_zero():\n    assert flag(0) == 0\n"
)


def _flag_project(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "flag.py").write_text(_FLAG)
    (tmp_path / "tests" / "test_flag.py").write_text(_FLAG_TEST)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\npythonpath = .\n"
    )
    return {
        **os.environ,
        "HOME": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(sys.path),
    }


def _cli(tmp_path, env, *extra):
    return subprocess.run(
        [sys.executable, "-m", "Wesker", "flag.py", "--max-per-category", "0", *extra],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _differs_at_12345(record: dict) -> bool:
    """Run the record's mutated line as ``flag`` and compare it with the original at 12345."""
    mutated = record["change"].split(" → ", 1)[1]
    ns: dict = {}
    # S102: the mutant's own source line, rebuilt to test its behaviour at the witness input
    exec(f"def flag(x):\n    {mutated}\n", ns)  # noqa: S102
    return ns["flag"](12345) != 1


def test_the_12345_fixture_reads_its_candidates_in_the_denominator_and_names_them(
    tmp_path,
):
    """P0 0.14's fixture through the real command: the probe agreements are candidates, never excluded."""
    env = _flag_project(tmp_path)
    raw = _cli(tmp_path, env, "--json")
    assert raw.returncode == 0, raw.stderr
    mutation = json.loads(raw.stdout)["mutation"]
    killed, total = mutation["total_killed"], mutation["total_mutants"]
    candidates = [
        s
        for s in mutation["survivors"]
        if s["survivor_class"] == "candidate_equivalent"
    ]
    assert killed == 6
    assert mutation["total_equivalent"] == 0  # nothing here is PROVEN
    assert mutation["total_candidate_equivalent"] == len(candidates) == total - killed
    assert all(s["equivalence_warrant"] == WARRANT_BOUNDARY_PROBE for s in candidates)
    assert "equivalent" not in {
        k for s in candidates for k in s
    }  # a candidate is never "equivalent"
    # Every candidate the old rate excluded differs from the original at 12345.
    assert all(_differs_at_12345(s) for s in candidates)
    assert mutation["kill_pct"] == round(100 * killed / total) != 100
    text = _cli(tmp_path, env)
    assert text.returncode == 0, text.stderr
    assert (
        f"Kill rate: {mutation['kill_pct']}% ({killed}/{total}: killed by assertion, exception "
        f"or crash, over {total} scored less 0 proven equivalent); 100% modulo "
        f"{len(candidates)} candidates"
    ) in text.stdout
    assert f"Candidate-equivalent — UNPROVEN: {len(candidates)}" in text.stdout


_GEN = "def gen(x):\n    if x > 100:\n        yield x\n"


def test_a_form_b_agreement_is_a_candidate_never_a_proof():
    """A runtime wrapper has no compiled body, so its agreement can only ever be a probe's."""

    def test_gen_small():
        assert list(gen(1)) == []  # noqa: F821  yields nothing: every yield wrapper agrees

    node, original, build = _wire(_GEN, "gen", test_gen_small)
    token = _SESSION_BASELINE.set(LazySessionBaseline(build))
    try:
        result = run_function_converged(
            node,
            f"{original.__code__.co_filename}::gen",
            {MutationCategory.OUTPUT},
            [test_gen_small],
            original,
            max_per_category=0,
        )
    finally:
        _SESSION_BASELINE.reset(token)
    agreed = [r for r in result.survivor_records if r.get("equivalence")]
    assert agreed, "the yield wrappers agree with an empty generator"
    assert {r["equivalence_warrant"] for r in agreed} == {WARRANT_FORM_B_PROBE}
    assert {r["equivalence"] for r in agreed} == {"candidate_equivalent"}
    assert result.total_equivalent == 0
    assert result.total_candidate_equivalent == len(agreed)


# ─── ruling 2: the rate excludes only PROVEN equivalents; the fraction shown is the one used ──────────


def test_the_kill_rate_excludes_only_proven_equivalents():
    assert kill_rate(6, 10, 0) == 60  # four candidates stay in the denominator
    assert kill_rate(6, 10, 4) == 100  # four PROVEN equivalents leave it
    assert kill_rate(0, 4, 4) == NONE_SCORED


def test_the_rate_line_shows_the_denominator_it_used_and_names_the_candidates():
    assert kill_rate_text(6, 11, 0, 5) == (
        "Kill rate: 55% (6/11: killed by assertion, exception or crash, over 11 scored less 0 "
        "proven equivalent); 100% modulo 5 candidates"
    )
    assert kill_rate_text(3, 5, 2, 0) == (
        "Kill rate: 100% (3/3: killed by assertion, exception or crash, over 5 scored less 2 "
        "proven equivalent)"
    )


# ─── ruling 3: one empty-denominator spelling, by one derivation, at every layer ─────────────────────


def _profile(killed, total, proven, candidates, dof=0, pinned=0):
    return ProfilingResult(
        function_key="m.py::f",
        total_mutants=total,
        total_killed=killed,
        total_survived=total - killed,
        total_equivalent=proven,
        total_candidate_equivalent=candidates,
        dof_total=dof,
        dof_pinned=pinned,
        dof_covered=dof,
        per_category=[
            CategoryResult(
                category=MutationCategory.VALUE,
                total=total,
                killed=killed,
                survived=total - killed,
                equivalent=proven,
                candidate_equivalent=candidates,
            )
        ],
    )


def _rollup(monkeypatch, results):
    monkeypatch.setattr("Wesker.ci.profile_file", lambda *a, **k: results)
    monkeypatch.setattr("Wesker.ci._load_cached_state", lambda root: None)
    return profile_codebase(".", ["m.py"], verbose=False)


_GRID = [
    (0, 0, 0, 0),  # nothing scored
    (0, 3, 3, 0),  # every scored mutant a PROVEN equivalent
    (0, 4, 0, 4),  # every scored mutant a candidate
    (6, 10, 0, 4),  # the 12345 shape
    (3, 5, 2, 0),
    (2, 7, 1, 3),
]


@pytest.mark.parametrize(("killed", "total", "proven", "candidates"), _GRID)
def test_engine_rollup_per_file_and_merge_agree_on_every_input(
    monkeypatch, killed, total, proven, candidates
):
    want = kill_rate(killed, total, proven)
    one = _profile(killed, total, proven, candidates).to_dict()
    assert one["effective_kill_pct"] == want
    report = _rollup(monkeypatch, [one])
    assert report["kill_pct"] == want
    if total:
        assert report["per_file"]["m.py"]["kill_pct"] == want
    assert report["total_candidate_equivalent"] == candidates
    empty = _rollup(monkeypatch, [])
    assert merge_reports([report])["kill_pct"] == want
    assert merge_reports([report, empty])["kill_pct"] == want


def test_an_empty_denominator_is_none_scored_everywhere(monkeypatch):
    one = _profile(0, 0, 0, 0).to_dict()
    assert one["effective_kill_pct"] == one["spec_pct"] == one["dof_pct"] == NONE_SCORED
    assert SamplingResult().to_dict()["effective_kill_pct"] == NONE_SCORED
    report = _rollup(monkeypatch, [one])
    merged = merge_reports([report])
    for surface in (report, merged):
        assert surface["kill_pct"] == surface["spec_pct"] == NONE_SCORED
        assert surface["dof_pct"] == NONE_SCORED
    # every scored mutant a PROVEN equivalent: the file row is `none_scored`, never 100 (nor "OK")
    proven = _rollup(monkeypatch, [_profile(0, 3, 3, 0).to_dict()])
    assert proven["per_file"]["m.py"]["kill_pct"] == NONE_SCORED
    assert rate_pct(0, 0) == NONE_SCORED


def test_the_action_never_says_pinned_or_a_number_over_nothing(
    tmp_path, monkeypatch, capsys
):
    report = {
        "spec_pct": NONE_SCORED,
        "dof_pct": NONE_SCORED,
        "kill_pct": NONE_SCORED,
        "total_dof": 0,
        "total_dof_pinned": 0,
        "survivors": [],
    }
    summary = _summary_markdown(report, "")
    assert "Every behavioral dimension is pinned" not in summary
    assert f"### {NONE_SCORED}" in summary and "0%" not in summary
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _write_outputs(report)
    written = out.read_text()
    assert f"spec-pct={NONE_SCORED}" in written and f"kill-pct={NONE_SCORED}" in written
    # nothing measured meets no threshold: it fails named, never passes or crashes
    assert _conclude(report, "", 80) == 1
    assert NONE_SCORED in capsys.readouterr().err
    pinned = {**report, "spec_pct": 100, "total_dof": 3, "total_dof_pinned": 3}
    assert "Every behavioral dimension is pinned" in _summary_markdown(pinned, "")


def test_mcdc_over_nothing_is_none_scored_never_verified():
    empty = _verify_mcdc([])
    assert empty["verified"] is False
    assert empty["standing"] == NONE_SCORED


# ─── ruling 4: SARIF and the Action never call a crash kill or a proof "no test distinguishes" ────────


def _records():
    base = {"function_key": "m.py::f", "category": "VALUE", "dimension": "VALUE:int"}
    result = ProfilingResult(
        survivor_records=[
            {**base, "mutant_id": "VALUE_s", "mutated_line": 2, "change": "a → s"},
            {
                **base,
                "mutant_id": "VALUE_c",
                "mutated_line": 3,
                "change": "a → c",
                "equivalence": "candidate_equivalent",
                "equivalence_warrant": WARRANT_BOUNDARY_PROBE,
            },
            {
                **base,
                "mutant_id": "VALUE_p",
                "mutated_line": 4,
                "change": "a → p",
                "equivalent": True,
                "equivalence": "proven_equivalent",
                "equivalence_warrant": WARRANT_BYTECODE,
            },
        ],
        killed_records=[
            {
                **base,
                "mutant_id": "VALUE_x",
                "mutated_line": 5,
                "change": "a → x",
                "killed_by": "crash",
                "test": "t",
            }
        ],
    )
    return [{**r, "function_key": "m.py::f"} for r in result.value_survivor_records]


def test_sarif_publishes_neither_a_proof_nor_a_crash_kill_as_no_test_distinguishes():
    log = to_sarif({"survivors": _records()})
    run = log["runs"][0]
    by_id = {r["partialFingerprints"]["weskerMutantId/v1"]: r for r in run["results"]}
    assert "VALUE_p" not in by_id  # a proven equivalent is no obligation
    crash = by_id["VALUE_x"]
    assert crash["ruleId"] == CRASH_RULE_ID
    assert "No test distinguishes" not in crash["message"]["text"]
    assert "No test notices" not in crash["message"]["text"]
    (crash_rule,) = [
        r for r in run["tool"]["driver"]["rules"] if r["id"] == CRASH_RULE_ID
    ]
    assert "every test still passed" not in json.dumps(crash_rule)
    assert "without any test noticing" not in json.dumps(crash_rule)
    assert by_id["VALUE_s"]["message"]["text"].startswith("No test distinguishes")
    assert "candidate-equivalent — UNPROVEN" in by_id["VALUE_c"]["message"]["text"]


def test_the_action_says_every_test_passed_only_of_survivors(capsys):
    records = _records()
    summary = _summary_markdown(
        {
            "spec_pct": 50,
            "dof_pct": 100,
            "total_dof": 2,
            "total_dof_pinned": 1,
            "survivors": records,
        },
        "",
    )
    survivors_part, crash_part = summary.split("only a crash distinguishes", 1)
    assert "every test still passed" in survivors_part
    assert "every test still passed" not in crash_part
    assert "`a → x`" in crash_part and "`a → x`" not in survivors_part
    assert "`a → p`" not in summary  # the proven equivalent is not listed
    assert "`a → c` (candidate-equivalent — UNPROVEN)" in survivors_part
    _annotate({"survivors": records})
    lines = capsys.readouterr().out.splitlines()
    crash_line = next(line for line in lines if "a → x" in line)
    assert "only a crash distinguishes" in crash_line
    assert not any("a → p" in line for line in lines)


# ─── ruling 5: MC/DC counts neither a compiling survivor nor a timeout ────────────────────────────────


def test_mcdc_site_outcomes():
    assert mcdc_site_outcome(1, False) == "killed"
    assert mcdc_site_outcome(0, False) == "survived"
    assert mcdc_site_outcome(1, True) == "undetermined"


def test_mcdc_never_covers_a_compiling_survivor_or_a_timeout(tmp_path, monkeypatch):
    target = tmp_path / "m.py"
    target.write_text("def f(a, b):\n    return a < b\n")

    class _Passed:
        returncode = 0

    monkeypatch.setattr("Wesker.metrics.subprocess.run", lambda *a, **k: _Passed())
    survived = _verify_mcdc_single(str(target), "f")
    assert survived["total"] > 0 and survived["covered"] == 0
    assert survived["status"] == "partial"
    assert not any(d.get("equivalent") for d in survived["details"])

    def _timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=60)

    monkeypatch.setattr("Wesker.metrics.subprocess.run", _timeout)
    timed_out = _verify_mcdc_single(str(target), "f")
    assert timed_out["covered"] == 0 and timed_out["total"] == 0
    assert timed_out["undetermined"] > 0
    assert timed_out["status"] == NONE_SCORED
    assert target.read_text() == "def f(a, b):\n    return a < b\n"  # restored


# ─── rulings 6 and 7: a proof is never re-opened; only a value kill settles the search ───────────────

_CATS = {MutationCategory.VALUE, MutationCategory.ARITHMETIC, MutationCategory.STATE}


def _wire(src, name, *tests):
    node = ast.parse(src).body[0]
    ns: dict = {}
    # S102: test fixture source
    exec(compile(ast.parse(src), f"<{name}-{len(tests)}>", "exec"), ns)  # noqa: S102
    original = ns[name]
    for t in tests:
        t.__globals__[name] = original
    files = {original.__code__.co_filename}

    def build(subset=None, fresh=False):
        return build_session_baseline(
            list(tests) if subset is None else list(subset), files
        )

    return node, original, build


def _run(fn, node, original, name, tests, holder, **kw):
    token = _SESSION_BASELINE.set(holder)
    try:
        return fn(
            node,
            f"{original.__code__.co_filename}::{name}",
            _CATS,
            list(tests),
            original,
            max_per_category=0,
            **kw,
        )
    finally:
        _SESSION_BASELINE.reset(token)


_DEAD = "def deadarm(x):\n    return x + (1 if True else 2)\n"


def test_a_proven_equivalent_is_never_reopened_or_overwritten(monkeypatch):
    def test_runs():
        deadarm(1)  # noqa: F821  reaches every mutant, pins nothing

    def test_value():
        assert deadarm(1) == 2  # noqa: F821

    node, original, build = _wire(_DEAD, "deadarm", test_runs, test_value)
    holder = LazySessionBaseline(build)
    holder.seed([test_runs])
    widening = {"on": False}
    reevaluated: list[str] = []
    real_expand, real_evaluate = LazySessionBaseline.expand, engine.evaluate_mutant

    def expand(self, *a, **k):
        widening["on"] = True
        return real_expand(self, *a, **k)

    def evaluate(mutant, *a, **k):
        if not widening["on"]:
            return real_evaluate(mutant, *a, **k)
        reevaluated.append(mutant.mutant_id)
        # every widen observation reaches no verdict: a proof must not be overwritten by one
        return MutantResult(mutant=mutant, killed=False, killed_by="undetermined")

    monkeypatch.setattr(LazySessionBaseline, "expand", expand)
    monkeypatch.setattr(engine, "evaluate_mutant", evaluate)
    result = _run(
        run_function_converged,
        node,
        original,
        "deadarm",
        [test_runs, test_value],
        holder,
        widen_tests=[test_value],
    )
    proven = [
        r
        for r in result.survivor_records
        if r.get("equivalence") == "proven_equivalent"
    ]
    assert len(proven) == result.total_equivalent >= 1
    assert all(r["equivalence_warrant"] == WARRANT_BYTECODE for r in proven)
    assert not {r["mutant_id"] for r in proven} & set(reevaluated)
    assert reevaluated  # the widen did run, over the open (non-proven) survivors


_ADDONE = "def addone(x):\n    return x + 1\n"


@pytest.mark.parametrize("fn", [run_function_converged, run_function_profiling])
@pytest.mark.parametrize("value_killer", [True, False])
def test_a_crash_killed_mutant_still_finds_its_value_killer(fn, value_killer):
    """The seed value-kills every mutant but `return None`, which it only crashes (`None - 2`)."""

    def test_ops():
        assert addone(1) - 2 == 0  # noqa: F821

    def test_runs():
        addone(3) + 0  # noqa: F821  reaches the line and only crashes the return_none mutant

    def test_value():
        assert addone(1) == 2  # noqa: F821

    widen = [test_runs, *([test_value] if value_killer else [])]
    node, original, build = _wire(_ADDONE, "addone", test_ops, *widen)
    holder = LazySessionBaseline(build)
    holder.seed([test_ops])
    result = _run(
        fn, node, original, "addone", [test_ops, *widen], holder, widen_tests=widen
    )
    (state,) = [r for r in result.killed_records if r["category"] == "STATE"]
    if value_killer:
        assert state["killed_by"] == "assertion"
        assert state["test"].endswith("test_value")
        assert result.value_killed == result.total_killed
    else:
        assert (
            state["killed_by"] == "crash"
        )  # the crash kill stands, the value question open
        assert result.value_killed == result.total_killed - 1
    # the seeded run reaches the kind of kill one run over every test from the start reaches
    # (which crash a crash-only mutant is credited to is order, and no ruling here)
    full = _run(
        fn,
        node,
        original,
        "addone",
        [test_ops, *widen],
        LazySessionBaseline(build),
    )
    (full_state,) = [r for r in full.killed_records if r["category"] == "STATE"]
    assert state["killed_by"] == full_state["killed_by"]
    if value_killer:
        assert state["test"] == full_state["test"]


def test_only_a_value_kill_settles_the_search():
    assert value_search_standing("assertion") == "settled"
    assert value_search_standing("exception") == "settled"
    assert value_search_standing("crash") == "open"
    assert value_search_standing("undetermined") == "no_kill"
    assert value_search_standing(None) == "no_kill"


# ─── ruling 8 (W#53): an identical mutant is never generated ─────────────────────────────────────────


def test_swap_never_transposes_two_identical_arguments():
    src = "def f(x):\n    return g(False, False, x)\n"
    node = ast.parse(src).body[0]
    mutants = generate_mutants(node, {MutationCategory.SWAP}, max_per_category=0)
    original = ast.dump(node)
    assert all(ast.dump(m.mutated_node) != original for m in mutants)
    bodies = {ast.unparse(m.mutated_node).splitlines()[-1].strip() for m in mutants}
    # its distinct transpositions are still asked, and the unwrap
    assert "return g(False, x, False)" in bodies
    assert "return g(x, False, False)" in bodies
    assert len(mutants) == estimate_universe_size(node, {MutationCategory.SWAP}) == 3
    keys = [ast.dump(a) for a in node.body[0].value.args]
    assert swap_plan(3, 10, keys) == ([(1, 2), (0, 2)], 0)
    # an identical pair spends no budget and is not withheld: it is not a question
    assert swap_plan(3, 1, keys) == ([(1, 2)], 1)


def test_a_key_list_shorter_than_the_call_is_an_index_error():
    # `arg_keys` is the call's own argument list, one key per positional argument; a shorter one is a
    # caller error, raised as the IndexError of reading a key that is not there (Detective's converge
    # named this exact outcome as the one no `--input` can pin).
    # The TYPE is the pin, asserted below: a different exception is a failed assertion, not a crash.
    with pytest.raises(Exception) as raised:
        swap_plan(2, -1, ["x"])
    assert raised.type is IndexError
