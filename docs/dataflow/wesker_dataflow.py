"""Wesker's CORE dataflow as an Apache Hamilton module.

Hamilton convention: a function's NAME is the value it produces, its PARAMETERS are the values it
consumes, and the DAG follows. This is a MODEL of the real producers/consumers traced with Serena and
an ast reference scan (see docs/DATAFLOW.md), not an executable copy of Wesker: bodies are stubs that
return a named string, because only the wiring is the claim. Each node's docstring names the real
symbol (file:line at Wesker 1.2.2, 2026-12-28) it stands for.

Reproduce:
    uv run --with 'apache-hamilton[visualization]' python docs/dataflow/wesker_dataflow.py
which builds the driver, lists the nodes, prints the DOT, and lists the ORPHANS (nodes nothing consumes
that are not declared final outputs of the pipeline).

Layer tags (``tag(layer=...)``): input | discovery | generation | measurement | result | wired_out |
dangling. ``DECLARED_OUTPUTS`` are the values Detective (the consumer) reads; every other sink is an
orphan in the sense of docs/DATAFLOW.md section C.
"""

from __future__ import annotations

from hamilton.function_modifiers import tag

# ───────────────────────── inputs (what Wesker takes) ─────────────────────────
# external inputs: func_node (ast of target function), project_root, source_file, categories budget knobs


@tag(layer="discovery")
def categories(func_node: str, two_sign: str, is_pure: str) -> str:
    """filter.filter_categories (filter.py:93): which MutationCategory apply to this function. OUTPUT
    (mu-) is in the set ONLY under two_sign=True (filter.py category_census); default False. Called by
    ci.profile_file/profile_function and by Detective.engine (1212, 1596) / plan.py:90."""
    return "categories"


@tag(layer="discovery")
def category_order(categories: str, cached_state: str) -> str:
    """filter.prioritize_categories (filter.py:200): survival-prior ordering. Consumed only by Wesker's
    own ci.py path into run_function_converged(category_order=...). Detective does not call it."""
    return "category_order"


@tag(layer="discovery")
def test_callables(project_root: str, source_file: str, func_node: str) -> str:
    """ci.discover_test_callables: the tests that may reach the function (3-layer discovery)."""
    return "test_callables"


@tag(layer="discovery")
def session_baseline(test_callables: str, project_root: str) -> str:
    """engine.build_session_baseline / LazySessionBaseline (engine.py:4660): suite-global trace of which
    test reaches which line. Feeds mutant scoping (mutant_scope_route) and reach classification."""
    return "session_baseline"


# ───────────────────────── generation: the mu (+/-) universe ─────────────────────────


@tag(layer="generation")
def dimension_budget(func_node: str, categories: str) -> str:
    """engine.dimension_budget (engine.py:5499): DOF-derived per-category budget, consumed only by
    generate_mutants when max_per_category is None and by dof_universe."""
    return "dimension_budget"


@tag(layer="generation")
def mu_plus_mutants(
    func_node: str, categories: str, dimension_budget: str, category_order: str, swap_plan_pairs: str
) -> str:
    """engine.generate_mutants (engine.py:5617), the mu+ branch: _ValueMutator/_BoundaryMutator/_Swap/
    _Arithmetic/_Logical/_Stmt/_Type + the STATE/EXCEPTION/DATAFLOW sub-mode generators. Each mutant is
    content-addressed (_content_mutant_id), carries .dimension and .mutated_line."""
    return "mu_plus_mutants"


@tag(layer="generation")
def swap_plan_pairs(func_node: str) -> str:
    """swap_plan.swap_plan (engine.py:1700): which argument pairs SWAP may transpose; also the
    withheld count read by filter.category_census (engine.py:3102 count_swap_withheld)."""
    return "swap_plan_pairs"


@tag(layer="generation")
def observed_return_types(session_baseline: str) -> str:
    """observed_return_types: typed fork of mu- Form A. Passed to generate_mutants by run_function_*;
    the observation comes from the baseline run."""
    return "observed_return_types"


@tag(layer="generation")
def mu_minus_mutants(func_node: str, categories: str, observed_return_types: str) -> str:
    """engine.generate_mutants, the OUTPUT branch: _generate_output_perturbations (Form A, AST rewrite of
    the return) and _generate_output_wrappers (Form B, runtime wrapper via mu_minus.form_b). Stamps
    Mutant.operator (mu_minus.operator_of) and Mutant.mode; polarity is a property = category OUTPUT."""
    return "mu_minus_mutants"


@tag(layer="generation")
def mutants(mu_plus_mutants: str, mu_minus_mutants: str) -> str:
    """The generated list that run_function_profiling / run_function_converged / run_function_sampling
    all obtain from one call to generate_mutants."""
    return "mutants"


@tag(layer="generation")
def universe_size(func_node: str, categories: str) -> str:
    """engine.estimate_universe_size (engine.py:10935): the count denominator, kept equal to generation by
    tests ('count == generation'). Read by policy, filter.category_census, run_function_converged and
    Detective.converge."""
    return "universe_size"


@tag(layer="generation")
def dof_total(func_node: str, categories: str, dimension_budget: str) -> str:
    """engine.dof_universe (engine.py:5545): sum of dimension_budget over categories. ONE reader:
    run_function_converged (engine.py:11468). Not read by run_function_profiling."""
    return "dof_total"


# ───────────────────────── static redundancy (slice 3 Task W) ─────────────────────────


@tag(layer="generation")
def static_subsumed(func_node: str, mutants: str) -> str:
    """subsumption.static_subsumption (subsumption.py:317): mutant id -> structural reason (dead_region,
    short_circuit_operand, same_site_dominated, identical_to_original). Marks, never removes."""
    return "static_subsumed"


# ───────────────────────── measurement ─────────────────────────


@tag(layer="measurement")
def mutant_scope(mutants: str, session_baseline: str) -> str:
    """engine.mutant_scope_route (engine.py:5187): which tests to run per mutant (test-impact scoping)."""
    return "mutant_scope"


@tag(layer="measurement")
def mutant_results(mutants: str, mutant_scope: str, test_callables: str) -> str:
    """engine.evaluate_mutant (engine.py:7668): install mutant, run scoped tests, disposition
    (killed / survived / not_entered / unscored ...). In process or via _isolated_worker."""
    return "mutant_results"


@tag(layer="measurement")
def equivalence_verdicts(mutants: str, mutant_results: str) -> str:
    """engine.check_equivalent (engine.py:11222) + tce.nodes_equivalent: proven-equivalent survivors.
    Called only from run_function_converged (engine.py:11680), never from run_function_profiling."""
    return "equivalence_verdicts"


# ───────────────────────── result (ProfilingResult) ─────────────────────────


@tag(layer="result")
def kill_matrix(mutant_results: str) -> str:
    """ProfilingResult.kill_matrix: mutant description -> first killing tests. Read by Detective audit.py."""
    return "kill_matrix"


@tag(layer="result")
def survivor_records(mutant_results: str, equivalence_verdicts: str) -> str:
    """ProfilingResult.survivor_records: each carries mutant_id, polarity, operator, mode (engine.py:10214
    etc.). Read by Detective.engine (3661 _sign_of, 4073) -> equivalence.py carrier."""
    return "survivor_records"


@tag(layer="result")
def killed_records(mutant_results: str) -> str:
    """ProfilingResult.killed_records: same sign fields, killed_by reason."""
    return "killed_records"


@tag(layer="result")
def totals(mutant_results: str, universe_size: str, dof_total: str) -> str:
    """total_mutants/total_killed/total_survived/universe_size/dof_*: the COMPLETE denominators."""
    return "totals"


@tag(layer="result")
def line_coverage(session_baseline: str) -> str:
    """ProfilingResult.line_coverage: read by Detective audit for line completeness."""
    return "line_coverage"


@tag(layer="result")
def profiling_result(
    totals: str,
    kill_matrix: str,
    survivor_records: str,
    killed_records: str,
    line_coverage: str,
    static_subsumed: str,
) -> str:
    """engine.ProfilingResult (engine.py:653): the single emitted object (to_dict -> JSON)."""
    return "profiling_result"


# ───────────────────────── wired outputs (a consumer reads them) ─────────────────────────


@tag(layer="wired_out")
def detective_survivor_sign_carrier(survivor_records: str) -> str:
    """Detective.engine._sign_of (engine.py:3661) -> equivalence.py (2447-2517, 2709): carries
    {mutant_id, polarity, operator, mode} for each survivor to the Uroboros-facing report."""
    return "carrier"


@tag(layer="wired_out")
def detective_audit(kill_matrix: str, totals: str, line_coverage: str) -> str:
    """Detective.audit / certify / converge read kill_matrix, totals, line_coverage."""
    return "audit"


@tag(layer="wired_out")
def detective_honest_cover_universe(static_subsumed: str) -> str:
    """Detective.converge (converge.py:3167-3172): frozenset(final_result.static_subsumed) is passed to
    exact_minimal_cover_2axis, so statically subsumed mutant ids are not obligations in the minimum
    cover (slice 3 Task D, section 13). The one production reader of static_subsumed outside Wesker."""
    return "honest_cover_universe"


# ───────────────────────── derived but DANGLING (nothing downstream reads them) ─────────────────────────


@tag(layer="dangling")
def distinct_obligations(kill_matrix: str, survivor_records: str, static_subsumed: str) -> str:
    """ProfilingResult.distinct_obligations (engine.py:840) -> subsumption.distinct_obligations. Emitted
    in to_dict (engine.py:1022); test-only: no production reader (only tests/test_static_subsumption_fold.py)."""
    return "distinct_obligations"


@tag(layer="dangling")
def empirical_redundancy_groups(kill_matrix: str) -> str:
    """ProfilingResult.empirical_redundancy_groups (engine.py:828): presentation only; emitted in
    to_dict (engine.py:1058); no reader outside tests."""
    return "empirical_redundancy_groups"


@tag(layer="dangling")
def mu_minus_catalog_standing(mu_minus_mutants: str) -> str:
    """mu_minus.MU_MINUS_CATALOG (mu_minus.py:237): descriptive table; only production reader is
    policy.py:619, which lists partial/unsupported rows. It does not drive generation."""
    return "mu_minus_catalog_standing"


DECLARED_OUTPUTS = {
    "profiling_result",
    "detective_survivor_sign_carrier",
    "detective_audit",
    "detective_honest_cover_universe",
}


def _build() -> object:
    import sys

    from hamilton import driver

    mod = sys.modules[__name__]
    return driver.Builder().with_modules(mod).build()


if __name__ == "__main__":
    dr = _build()
    variables = dr.list_available_variables()
    consumed: set[str] = set()
    for v in variables:
        for dep in v.required_dependencies | v.optional_dependencies:
            consumed.add(dep)
    names = [v.name for v in variables]
    print("NODES", len(names))
    for v in variables:
        tags = v.tags.get("layer", "input" if v.is_external_input else "")
        print(f"  {v.name:34} [{tags}]  <- {sorted(v.required_dependencies)}")
    print("EXTERNAL INPUTS:", sorted(v.name for v in variables if v.is_external_input))
    sinks = [n for n in names if n not in consumed]
    print("SINKS (nothing consumes):", sorted(sinks))
    print("ORPHANS (sinks not declared outputs):", sorted(s for s in sinks if s not in DECLARED_OUTPUTS))
    print("DOT:")
    print(dr.display_all_functions(None, render_kwargs={"view": False}) if False else "")
    try:
        g = dr.display_all_functions()
        print(g.source)
    except Exception as e:  # graphviz not installed -> still emit edges
        print("(graphviz unavailable:", e, ")")
        for v in variables:
            for d in sorted(v.required_dependencies):
                print(f"  {d} -> {v.name}")
