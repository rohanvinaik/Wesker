#!/usr/bin/env python3
"""Wesker — specification metrics engine for badge generation.

Named after the super-mutation antagonist, Wesker is ModelAtlas's CI-integrated
mutation testing and MC/DC verification system. It uses the same in-process
AST mutation engine as LintGate — no subprocess-per-mutant, no file rewrites.

Approach (from LintGate mutation theory):
- In-process evaluation: mutants are compiled as AST, monkey-patched into test
  namespaces, and evaluated directly. No subprocess overhead.
- Categorical stratification: generates mutants per semantic category
  (VALUE, BOUNDARY, SWAP, STATE, TYPE) via Monty Hall filtering.
- Function-scoped: walks each function's AST independently.
- MC/DC verification: text-level operator swaps on scoring core with
  equivalent mutant detection for boundary operators.

Computes:
- Mutation kill rate (in-process, full codebase)
- MC/DC (DO-178C Level A) verification on scoring core
- Mean sigma (specification complexity)
- Test count and test-to-code ratio

Designed to run in CI in <10 minutes.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from Wesker.ci import completeness_warnings, describe_harness, profile_codebase
from Wesker.rates import NONE_SCORED, kill_rate_text, pct_text
from Wesker.self_profile import profiler_for_targets

# ---------------------------------------------------------------------------
# Project configuration — auto-discovered from pyproject.toml
# ---------------------------------------------------------------------------


def _load_config() -> dict:
    """Load Wesker config from the calling project's pyproject.toml.

    Reads [tool.wesker] section. Falls back to auto-detection from
    [tool.coverage.run].source, [tool.hatch.build], or src/ layout.

    Config keys:
        source_dir: str — source directory (e.g. "src/prism")
        exclude: list[str] — files to exclude from mutation profiling
        mcdc_targets: list[list[str]] — [[file, function], ...] for MC/DC
        project_name: str — display name (defaults to pyproject.toml [project].name)
        max_per_category: int — mutants per category per pass. Unset (the default)
            derives the budget per function from its own degrees of freedom, so a
            single pass covers every behavioral dimension; 0 = exhaustive.
        convergence_passes: int — number of convergence passes (default 1: DOF
            coverage is complete after one pass; more only deepen within dimensions)
    """
    config: dict = {
        "source_dir": "",
        "exclude": [],
        "mcdc_targets": [],
        "project_name": "Project",
        "max_per_category": None,
        "convergence_passes": 1,
    }

    pyproject = Path("pyproject.toml")
    if not pyproject.exists():
        return config

    import tomllib

    try:
        data = tomllib.loads(pyproject.read_text())
    # an unreadable file, or invalid TOML: defaults
    except (OSError, ValueError):
        return config

    # Project name
    project_name = data.get("project", {}).get("name", "")
    if project_name:
        config["project_name"] = project_name

    # Explicit [tool.wesker] config takes priority
    wesker = data.get("tool", {}).get("wesker", {})
    if wesker:
        config["source_dir"] = wesker.get("source_dir", config["source_dir"])
        config["exclude"] = set(wesker.get("exclude", []))
        config["mcdc_targets"] = [tuple(t) for t in wesker.get("mcdc_targets", [])]
        config["max_per_category"] = wesker.get(
            "max_per_category", config["max_per_category"]
        )
        config["convergence_passes"] = wesker.get(
            "convergence_passes", config["convergence_passes"]
        )
        if config["source_dir"]:
            return config

    # Auto-detect source_dir from coverage config
    cov_source = (
        data.get("tool", {}).get("coverage", {}).get("run", {}).get("source", [])
    )
    if cov_source:
        config["source_dir"] = cov_source[0]
        cov_omit = (
            data.get("tool", {}).get("coverage", {}).get("run", {}).get("omit", [])
        )
        config["exclude"] = set(cov_omit)
        return config

    # Auto-detect from hatch build config
    hatch_pkgs = (
        data.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
        .get("packages", [])
    )
    if hatch_pkgs:
        config["source_dir"] = hatch_pkgs[0]
        return config

    # Last resort: look for src/*/ directories
    src = Path("src")
    if src.is_dir():
        subdirs = [
            d for d in src.iterdir() if d.is_dir() and not d.name.startswith("_")
        ]
        if len(subdirs) == 1:
            config["source_dir"] = str(subdirs[0])

    return config


def _discover_targets(config: dict) -> list[str]:
    """Discover all testable Python files under the source directory."""
    source_dir = config.get("source_dir", "")
    if not source_dir or not Path(source_dir).is_dir():
        return []

    exclude = {str(Path(p)) for p in config.get("exclude", [])}
    targets = []
    for py in sorted(Path(source_dir).rglob("*.py")):
        path_str = str(py)
        if path_str in exclude:
            continue
        if py.name == "__init__.py" or "__pycache__" in path_str:
            continue
        targets.append(path_str)
    return targets


# ---------------------------------------------------------------------------
# Sigma computation
# ---------------------------------------------------------------------------


def _count_functions(filepath: str) -> list[tuple[str, int]]:
    """Count functions and estimate sigma from AST complexity."""
    source = Path(filepath).read_text()
    tree = ast.parse(source)
    functions = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            comparisons = sum(1 for _ in ast.walk(node) if isinstance(_, ast.Compare))
            returns = sum(1 for _ in ast.walk(node) if isinstance(_, ast.Return))
            branches = sum(
                1 for _ in ast.walk(node) if isinstance(_, (ast.If, ast.IfExp))
            )
            sigma_est = max(comparisons + returns + branches, 1)
            functions.append((node.name, sigma_est))
    return functions


def _compute_sigma(targets: list[str]) -> tuple[int, int]:
    """Compute sigma from all target files."""
    total_sigma = 0
    func_count = 0
    for target in targets:
        if Path(target).exists():
            funcs = _count_functions(target)
            for _, sigma in funcs:
                total_sigma += sigma
                func_count += 1
    return func_count, total_sigma


# ---------------------------------------------------------------------------
# Test / LOC counting
# ---------------------------------------------------------------------------


def _count_tests() -> int:
    """Count total test functions via pytest collection."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "--co", "-q"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return sum(1 for line in result.stdout.splitlines() if "::" in line)


def _count_source_loc(source_dir: str, exclude: set[str] | None = None) -> int:
    """Count non-blank, non-comment lines in the configured source directory."""
    exclude = exclude or set()
    root = Path(source_dir) if source_dir else Path(".")
    total = 0
    for py in root.rglob("*.py"):
        if str(py) in exclude:
            continue
        for line in py.read_text().splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                total += 1
    return total


# ---------------------------------------------------------------------------
# MC/DC verification (text-level operator swaps)
# ---------------------------------------------------------------------------

# Full ROR universe: each relational operator maps to all 5 alternatives.
# Offutt & Voas (1996) prove this subsumes MC/DC; Kaminski et al. (2013)
# show the minimal sufficient subset is 3 per operator, but we test all 5
# to cover the complete mutation universe.
_TEXT_OP_SWAPS: dict[str, list[str]] = {
    " <= ": [" < ", " >= ", " > ", " == ", " != "],
    " >= ": [" > ", " <= ", " < ", " == ", " != "],
    " < ": [" <= ", " > ", " >= ", " == ", " != "],
    " > ": [" >= ", " < ", " <= ", " == ", " != "],
    " == ": [" != ", " < ", " <= ", " > ", " >= "],
    " != ": [" == ", " < ", " <= ", " > ", " >= "],
}

_AST_TO_TEXT = {
    "LtE": " <= ",
    "Lt": " < ",
    "GtE": " >= ",
    "Gt": " > ",
    "Eq": " == ",
    "NotEq": " != ",
}


def _mutate_line(source: str, lineno: int, op_text: str, swap_text: str) -> str | None:
    """Swap a single operator on a specific line via text replacement."""
    lines = source.splitlines(keepends=True)
    idx = lineno - 1
    if idx < 0 or idx >= len(lines):
        return None
    if op_text not in lines[idx]:
        return None
    lines[idx] = lines[idx].replace(op_text, swap_text, 1)
    result = "".join(lines)
    return result if result != source else None


@dataclass(frozen=True)
class _ConditionSite:
    """One comparison-operator swap site: where it is, and what it becomes.

    Was a dict literal, which inferred as ``dict[str, int | str]`` — so every field read
    returned ``int | str`` and none of the four could be passed to a typed parameter. `ty`
    found it where the bag met ``_mutate_line(source, lineno: int, op_text: str, ...)``: three
    arguments in one call, each unprovable at the boundary, and the call itself correct only
    because the two dict literals happen to agree with the signature.

    Frozen because a site is a FACT ABOUT THE SOURCE — it is read to build a mutant, never
    edited. The mutant is the new thing; the site stays what the AST said.
    """

    line: int
    op_text: str
    swap_text: str
    description: str


def mcdc_site_outcome(returncode: int, timed_out: bool) -> str:
    """What one MC/DC operator swap's suite run is evidence of (B-classes, pure — pinned).

    Two readings here were false. A swap the suite did not fail on was counted COVERED whenever the
    mutated file compiled, as "equivalent": every compiling survivor, so MC/DC read verified over
    conditions no test distinguishes. And a run that timed out was counted killed, though a wall bound
    shows only that the run did not finish in time.

      "killed"        the suite failed under the swap (a nonzero exit)
      "survived"      the suite passed under the swap: the condition is not covered, and nothing here
                      shows the swap equivalent
      "undetermined"  the run hit its timeout: no verdict, so neither covered nor uncovered
    """
    if timed_out:
        return "undetermined"
    return "killed" if returncode != 0 else "survived"


def mcdc_standing(covered: int, total: int, undetermined: int) -> str:
    """The MC/DC verdict over ``total`` scored swaps, ``covered`` of them killed (B-classes, pure — pinned).

    ``total`` counts the swaps that reached a verdict; ``undetermined`` the ones that did not, outside it.

      "none_scored"  no swap reached a verdict: nothing was measured, so nothing is verified. This was
                     ``verified: True`` over 0 conditions
      "verified"     every scored swap was killed and none is undetermined
      "partial"      some swap survived, or some reached no verdict
    """
    if total <= 0:
        return NONE_SCORED
    if covered == total and undetermined == 0:
        return "verified"
    return "partial"


def _verify_mcdc_single(filepath: str, func_name: str) -> dict:
    """Verify MC/DC for a single function via text-level operator swaps."""
    source = Path(filepath).read_text()
    tree = ast.parse(source)

    func_node = None
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == func_name
        ):
            func_node = node
            break

    if func_node is None:
        return {"function": func_name, "status": "not_found", "covered": 0, "total": 0}

    condition_sites: list[_ConditionSite] = []
    for child in ast.walk(func_node):
        if isinstance(child, ast.Compare):
            for op in child.ops:
                op_name = type(op).__name__
                op_text = _AST_TO_TEXT.get(op_name)
                if op_text:
                    swaps = _TEXT_OP_SWAPS.get(op_text, [])
                    for swap_text in swaps:
                        condition_sites.append(
                            _ConditionSite(
                                line=child.lineno,
                                op_text=op_text,
                                swap_text=swap_text,
                                description=f"{op_text.strip()} -> {swap_text.strip()}",
                            )
                        )

    if not condition_sites:
        return {
            "function": func_name,
            "status": "no_conditions",
            "covered": 0,
            "total": 0,
        }

    covered = 0
    total = 0
    undetermined = 0
    details = []
    path = Path(filepath)

    for site in condition_sites:
        mutated = _mutate_line(source, site.line, site.op_text, site.swap_text)
        if mutated is None or mutated == source:
            continue

        try:
            path.write_text(mutated)
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "pytest", "tests/", "-x", "-q", "--tb=no"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                outcome = mcdc_site_outcome(result.returncode, False)
            except subprocess.TimeoutExpired:
                outcome = mcdc_site_outcome(0, True)
        finally:
            path.write_text(source)
        # B-classes: only a kill covers a condition. A survivor is uncovered (compiling proves no
        # equivalence), and a timeout is no verdict, kept out of the denominator and counted.
        if outcome == "undetermined":
            undetermined += 1
        else:
            total += 1
            if outcome == "killed":
                covered += 1
        details.append(
            {
                "line": site.line,
                "swap": site.description,
                "killed": outcome == "killed",
                "outcome": outcome,
            }
        )

    return {
        "function": func_name,
        "status": mcdc_standing(covered, total, undetermined),
        "covered": covered,
        "total": total,
        "undetermined": undetermined,
        "details": details,
    }


def _discover_mcdc_targets(source_files: list[str]) -> list[tuple[str, str]]:
    """Auto-discover functions with relational operators for MC/DC verification."""
    targets = []
    for filepath in source_files:
        if not Path(filepath).exists():
            continue
        try:
            source = Path(filepath).read_text()
            tree = ast.parse(source)
        # unreadable, undecodable (a ValueError) or unparseable: not an MC/DC candidate
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                has_compare = any(
                    isinstance(child, ast.Compare) for child in ast.walk(node)
                )
                if has_compare:
                    targets.append((filepath, node.name))
    return targets


def _verify_mcdc(targets: list[tuple[str, str]]) -> dict:
    """Verify MC/DC across all target functions."""
    results = []
    total_covered = 0
    total_conditions = 0
    total_undetermined = 0

    for filepath, func_name in targets:
        if not Path(filepath).exists():
            continue
        result = _verify_mcdc_single(filepath, func_name)
        results.append(result)
        total_covered += result["covered"]
        total_conditions += result["total"]
        total_undetermined += result.get("undetermined", 0)

    # One standing over the whole run (B-classes): 0 scored conditions is `none_scored`, never
    # `verified: True` — `all(...)` over an empty sequence was the vacuous truth that said it was.
    standing = mcdc_standing(total_covered, total_conditions, total_undetermined)
    return {
        "verified": standing == "verified",
        "standing": standing,
        "functions_checked": len(results),
        "functions_verified": sum(1 for r in results if r["status"] == "verified"),
        "conditions_covered": total_covered,
        "conditions_total": total_conditions,
        "conditions_undetermined": total_undetermined,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _write_metrics(metrics: dict) -> None:
    """Write to GITHUB_ENV if available, else print."""
    env_file = os.environ.get("GITHUB_ENV")
    if env_file:
        with open(env_file, "a") as f:
            f.writelines(f"{k}={v}\n" for k, v in metrics.items())
    else:
        for k, v in metrics.items():
            print(f"  {k}={v}")


def main():
    config = _load_config()
    project_name = config["project_name"]

    print("=" * 60)
    print(f"Wesker — {project_name} Specification Metrics")
    print("=" * 60)

    targets = _discover_targets(config)
    print(f"\nTargets: {len(targets)} files")

    # 1. Mutation profiling (in-process, multi-pass convergence)
    passes = config.get("convergence_passes", 1)
    max_per_cat = config.get("max_per_category")
    budget_note = (
        "DOF-derived budget"
        if max_per_cat is None
        else ("exhaustive" if max_per_cat == 0 else f"{max_per_cat}/cat")
    )
    print(
        f"\n[1/4] Running in-process mutation profiling ({passes} pass"
        f"{'' if passes == 1 else 'es'}, {budget_note})..."
    )
    # Judge every mutant with pytest itself — real fixtures, conftest, parametrization,
    # setup/teardown, and pytest's own pass/fail verdict. The legacy path calls test
    # functions directly, which SKIPS every fixture-taking test (so a mutant only such
    # a test could kill is scored a survivor) and, where collection fails outright,
    # scores their missing-fixture crashes as kills — a fabricated 100%. A CI badge
    # must not be able to report either number without saying so.
    # Wesker profiling Wesker runs from a private copy of the package (see
    # Wesker.self_profile); every other project resolves to the public engine here, unchanged.
    mutation = profiler_for_targets(targets)(
        ".",
        targets,
        budget_ms_per_file=15000,
        max_per_category=max_per_cat,
        passes=passes,
    )
    execution_mode = "pytest-live"
    if mutation is None:
        # Degrade only OUT LOUD. Projects without pytest are still supported — the
        # silent version of this fallback is precisely what let a fixture-driven repo
        # publish a fabricated kill rate, so the mode travels with the numbers.
        execution_mode = "legacy-direct-call"
        print(
            "  !! WARNING: no live pytest session (pytest missing, or collection\n"
            "     failed/collected nothing). Falling back to the LEGACY direct-call\n"
            "     runner: fixture-taking tests cannot run, so this kill rate is NOT\n"
            "     a standards-compliant mutation score. Fix collection to restore it.",
            file=sys.stderr,
        )
        mutation = profile_codebase(
            ".",
            targets,
            budget_ms_per_file=15000,
            max_per_category=max_per_cat,
            passes=passes,
        )
    mutation["execution_mode"] = execution_mode
    print(f"  Execution: {execution_mode}")
    # A cut or no-verdict function's mutants are missing from both sides of the ratio below; the
    # one renderer every text surface shares names each under its remedy (W#51).
    warnings = completeness_warnings(mutation)
    if warnings:
        print(warnings, file=sys.stderr)
    universe = mutation.get("total_universe", 0)
    coverage_note = (
        f" [{mutation['total_mutants']}/{universe} sampled]"
        if universe > mutation["total_mutants"]
        else ""
    )
    # The kill rate over the denominator it was computed from, the candidates named (B-classes).
    rate_line = kill_rate_text(
        mutation["total_killed"],
        mutation["total_mutants"],
        mutation.get("total_equivalent", 0),
        mutation.get("total_candidate_equivalent", 0),
    )
    print(
        f"  Mutation: {rate_line}, across {mutation['total_functions']} functions"
        f"{coverage_note}"
    )
    if mutation.get("total_dof"):
        print(
            f"  DOF: {mutation['total_dof_covered']}/{mutation['total_dof']} dimensions "
            f"({pct_text(mutation['dof_pct'])}) covered by "
            f"{mutation['total_mutants']}/{universe} mutants"
        )
    for f, d in sorted(mutation["per_file"].items()):
        # "OK" only for a measured 100: a file with nothing in its denominator (every scored
        # mutant a proven equivalent) is `none_scored`, never "OK" (B-classes).
        status = "OK" if d["kill_pct"] == 100 else pct_text(d["kill_pct"])
        file_note = (
            f" [{d['total']}/{d.get('universe', d['total'])}]"
            if d.get("universe", 0) > d["total"]
            else ""
        )
        print(f"    {f}: {d['killed']}/{d['total']} ({status}){file_note}")

    # 2. MC/DC verification (CI only — each condition requires a full pytest run)
    #
    # Methodology: ROR (Relational Operator Replacement) mutation testing.
    # Each relational operator is swapped with all 5 alternatives (full ROR
    # universe). Offutt & Voas (1996) formally prove mutation testing subsumes
    # MC/DC; Kaminski, Ammann & Offutt (2013) show ROR mutation is strictly
    # stronger than MC/DC in fault detection power.
    #
    # Target discovery: functions are auto-discovered by AST scan — any
    # function containing ast.Compare nodes (relational operators) is included.
    # Explicit [tool.wesker] mcdc_targets override auto-discovery.
    run_mcdc = (
        os.environ.get("GITHUB_ACTIONS") == "true"
        or os.environ.get("WESKER_MCDC") == "1"
    )
    if run_mcdc:
        mcdc_targets = config.get("mcdc_targets", [])
        if not mcdc_targets:
            mcdc_targets = _discover_mcdc_targets(targets)
        mcdc_label = "configured" if config.get("mcdc_targets") else "auto-discovered"
        print(
            f"\n[2/4] Verifying MC/DC on {len(mcdc_targets)} functions ({mcdc_label})..."
        )
        mcdc = _verify_mcdc(mcdc_targets)
        mcdc_status = {"verified": "Verified", "partial": "Partial"}.get(
            mcdc["standing"], mcdc["standing"]
        )
        mcdc_detail = (
            f"{mcdc['conditions_covered']}/{mcdc['conditions_total']} conditions"
            + (
                f", {mcdc['conditions_undetermined']} undetermined (timed out)"
                if mcdc["conditions_undetermined"]
                else ""
            )
        )
        print(f"  MC/DC: {mcdc_status} ({mcdc_detail})")
    else:
        print(
            "\n[2/4] MC/DC verification — skipped (CI only, set WESKER_MCDC=1 to run locally)"
        )
        # Not run is not verified (B-classes): the placeholder said `verified: True` here.
        mcdc = {
            "verified": False,
            "standing": "skipped",
            "functions_checked": 0,
            "functions_verified": 0,
            "conditions_covered": 0,
            "conditions_total": 0,
            "results": [],
        }
        mcdc_status = "Skipped"
        mcdc_detail = "CI only"

    # 3. Sigma computation
    print("\n[3/4] Computing specification complexity...")
    func_count, total_sigma = _compute_sigma(targets)
    mean_sigma = round(total_sigma / max(func_count, 1), 1)
    print(f"  Mean sigma: {mean_sigma} across {func_count} functions")

    # 4. Test metrics
    print("\n[4/4] Counting tests and source...")
    test_count = _count_tests()
    source_loc = _count_source_loc(config["source_dir"], config.get("exclude", set()))
    ratio = round(source_loc / max(test_count, 1), 1)
    print(f"  Tests: {test_count} | Source: {source_loc} LOC | Ratio: 1:{ratio}")

    # Output
    metrics = {
        "MUTATION_KILLED": mutation["total_killed"],
        "MUTATION_TOTAL": mutation["total_mutants"],
        # PROVEN equivalents (bytecode identity), and the unproven candidates apart (B-classes).
        "MUTATION_EQUIVALENT": mutation.get("total_equivalent", 0),
        "MUTATION_CANDIDATE_EQUIVALENT": mutation.get("total_candidate_equivalent", 0),
        "MUTATION_UNIVERSE": mutation.get("total_universe", 0),
        "MUTATION_KILL_PCT": mutation["kill_pct"],
        "MUTATION_PASSES": mutation.get("passes", 1),
        # How the mutants were JUDGED. Exported because it qualifies every number
        # above it: "pytest-live" is a standards-compliant mutation score (pytest ran
        # the suite, fixtures and all); "legacy-direct-call" cannot run fixture-taking
        # tests and is therefore NOT comparable to mutmut/cosmic-ray. A consumer that
        # badges the kill rate without reading this is publishing an unqualified claim.
        "EXECUTION_MODE": mutation.get("execution_mode", "unknown"),
        # Functions cut short by the per-file budget. Non-zero disqualifies
        # MUTATION_KILL_PCT as a mutation score — it is then a partial sample.
        "MUTATION_TRUNCATED": mutation.get("total_truncated", 0),
        # DOF coverage — exact (singleton covers), so it badges as a measured
        # fraction of the behavioral-dimension space, not a sampling estimate.
        "DOF_TOTAL": mutation.get("total_dof", 0),
        "DOF_COVERED": mutation.get("total_dof_covered", 0),
        "DOF_PCT": mutation["dof_pct"],
        "MEAN_SIGMA": mean_sigma,
        "TEST_COUNT": test_count,
        "SOURCE_LOC": source_loc,
        "TEST_RATIO": f"1:{ratio}",
        "FUNC_COUNT": func_count,
        "MCDC_STATUS": mcdc_status,
        "MCDC_COVERED": mcdc["conditions_covered"],
        "MCDC_TOTAL": mcdc["conditions_total"],
        "MCDC_FUNCTIONS": f"{mcdc['functions_verified']}/{mcdc['functions_checked']}",
    }

    print(f"\n{'=' * 60}")
    print(f"Mutation: {rate_line}{coverage_note}")
    print(describe_harness(mutation))
    print(f"MC/DC: {mcdc_status} — {mcdc_detail}")
    print(f"Mean sigma: {mean_sigma} across {func_count} functions")
    print(f"Tests: {test_count} | Source: {source_loc} LOC | Ratio: 1:{ratio}")
    print(f"{'=' * 60}")

    _write_metrics(metrics)

    # Write reports for auditing
    report_dir = Path(".wesker")
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "mcdc_report.json").write_text(json.dumps(mcdc, indent=2))
    (report_dir / "mutation_report.json").write_text(json.dumps(mutation, indent=2))
    print(f"\nReports: {report_dir}/")


if __name__ == "__main__":
    main()
