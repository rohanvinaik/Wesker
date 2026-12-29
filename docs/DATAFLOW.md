# Wesker dataflow

What Wesker is, what it does, and what flows where, as a checkable fact. Measured on `main`, Wesker 1.2.2, 2026-12-28; refreshed at HEAD `7164222` (Wesker 1.3.0, 2026-12-29). Read-only survey: Wesker's code was not changed; this file and `docs/dataflow/wesker_dataflow.py` are the only additions. Refresh note: Detective now reads `static_subsumed` (`Detective/converge.py:3167-3172`); §C1, §D and §E are corrected accordingly.

**Method (three tools, per `project-composition.md`).**
- **aider-map**: the PageRank symbol map selected the centre of the package: `engine.py` (generation, measurement, `ProfilingResult`), `ci.py` (discovery, profiling entry points), `filter.py`, `subsumption.py`, `mu_minus.py`, `policy.py`.
- **Serena** (Wesker activated, session `68c6e3c8`): `find_referencing_symbols` on `generate_mutants`, `run_function_profiling`, `evaluate_mutant`. This gave the real producers/consumers inside `engine.py` and the tests. Serena's references cover Wesker only (the active project), so cross-repo consumers were checked with a second pass: an `ast` reference scan (`Name`, `Attribute`, import-alias nodes) over Wesker, Detective, Uroboros and Wesker's tests. Every "no consumer" claim below is from that scan, not from a text grep.
- **Hamilton**: the core dataflow is modelled in `docs/dataflow/wesker_dataflow.py` (34 nodes: 28 functions and 6 external inputs). The wiring below is read off the built driver.

Limits stated up front: Hamilton node bodies are stubs (only the wiring is the claim); the model is the core, not all 816 symbols; dynamic dispatch (`__import__("Wesker.mu_minus", ...)` in the Form B decorator, `getattr`, pytest hooks) is not in a reference scan.

## A. The pipeline: input → output

**Takes:** one target function (its `ast.FunctionDef`), the project root and source file, the test suite (discovered), and policy knobs (`two_sign`, `is_pure`, `max_per_category`, budgets, `isolated`).

**Stages**

| # | Stage | Real symbol | Produces |
|---|---|---|---|
| 1 | Category selection | `filter.filter_categories` `filter.py:93` (via `category_census`) | the set of `MutationCategory` whose universe is non-empty. `OUTPUT` (μ⁻) is in the set only when `two_sign=True` |
| 2 | Category order | `filter.prioritize_categories` `filter.py:200` | survival-prior order (Wesker's own `ci.py` path only) |
| 3 | Test discovery | `ci.discover_test_callables` | the callables that may reach the function |
| 4 | Suite baseline | `engine.build_session_baseline` / `LazySessionBaseline` `engine.py:4660` | which test reaches which line; observed return types |
| 5 | **Generation** | `engine.generate_mutants` `engine.py:5617` | `list[Mutant]`: the μ⁺ mutators (`_ValueMutator`, `_BoundaryMutator`, `_SwapMutator`, `_Arithmetic`, `_Logical`, `_Stmt`, `_Type`, and the STATE/EXCEPTION/DATAFLOW sub-mode generators), and for OUTPUT `_generate_output_perturbations` (Form A, AST rewrite of a `return`) and `_generate_output_wrappers` (Form B, runtime wrapper from `mu_minus.form_b`) |
| 6 | Static marking | `subsumption.static_subsumption` `subsumption.py:317` (Task W) | `dict[mutant_id, reason]` |
| 7 | Scoping | `engine.mutant_scope_route` `engine.py:5187` | which tests run per mutant |
| 8 | **Measurement** | `engine.evaluate_mutant` `engine.py:7668` (in process, or `_isolated_worker`) | a disposition per mutant: killed / survived / not_entered / unscored… |
| 9 | Equivalence | `engine.check_equivalent` `engine.py:11222`, `tce.nodes_equivalent` | proven-equivalent survivors (`run_function_converged` only) |
| 10 | Assembly | `engine.ProfilingResult` `engine.py:653` | `kill_matrix`, `survivor_records`, `killed_records`, totals, `universe_size`, `line_coverage`, `static_subsumed`, … |

**Emits:** one `ProfilingResult` (`.to_dict()` is the JSON). Survivor and killed records carry `mutant_id`, `polarity`, `operator`, `mode` (`engine.py:10214`, `10308`, `10605`, `11712`, `11955`).

**Two entry paths** (this is the first thing the Hamilton model forced out):

- **Path W (Wesker's own):** `cli.py:179` / `action.py` / `metrics.py:536` → `ci.profile_codebase` (`ci.py:1848`) → `ci.profile_file` (`ci.py:1292`, calls at `1354`) or `ci.profile_function` (`ci.py:1380`, calls at `1450`) → **`run_function_converged`**. It filters, prioritises, then converges over passes.
- **Path D (Detective's):** `Detective/engine.py:1448` calls **`run_function_profiling`** directly and `generate_mutants` again for counts and ids (`Detective/engine.py:1597`, `3950`, `3972`; `plan.py:90`). It never calls `run_function_converged`, `prioritize_categories` or `check_equivalent` (scan: 0 Detective references each).

So there are **two measurement loops** (`run_function_profiling`, `run_function_converged`) over one generator. They are not the same function: `dof_universe`, `check_equivalent` and `coverage_floor` are read only inside `run_function_converged` (`engine.py:11468`, `11680`, `11001`). Detective, the consumer the thesis cares about, does not go through them.

## B. The core as a Hamilton DAG

Model: `docs/dataflow/wesker_dataflow.py`. Reproduce:

```
cd ~/tools/Wesker && uv run --with 'apache-hamilton[visualization]' python docs/dataflow/wesker_dataflow.py
```

It builds the driver, prints the node list, the sinks, the orphans and the DOT. Result: **34 nodes** (28 computed, 6 inputs: `func_node`, `two_sign`, `is_pure`, `cached_state`, `project_root`, `source_file`).

Edges (value ← what it consumes):

```
categories          ← func_node, is_pure, two_sign
category_order      ← categories, cached_state
test_callables      ← func_node, project_root, source_file
session_baseline    ← test_callables, project_root
dimension_budget    ← func_node, categories
swap_plan_pairs     ← func_node
mu_plus_mutants     ← func_node, categories, dimension_budget, category_order, swap_plan_pairs
observed_return_types ← session_baseline
mu_minus_mutants    ← func_node, categories, observed_return_types
mutants             ← mu_plus_mutants, mu_minus_mutants
universe_size       ← func_node, categories
dof_total           ← func_node, categories, dimension_budget
static_subsumed     ← func_node, mutants
mutant_scope        ← mutants, session_baseline
mutant_results      ← mutants, mutant_scope, test_callables
equivalence_verdicts← mutants, mutant_results
kill_matrix, killed_records ← mutant_results
survivor_records    ← mutant_results, equivalence_verdicts
line_coverage       ← session_baseline
totals              ← mutant_results, universe_size, dof_total
profiling_result    ← totals, kill_matrix, survivor_records, killed_records, line_coverage, static_subsumed
detective_survivor_sign_carrier ← survivor_records          (wired out)
detective_audit     ← kill_matrix, totals, line_coverage    (wired out)
distinct_obligations← kill_matrix, survivor_records, static_subsumed   (dangling)
empirical_redundancy_groups ← kill_matrix                  (dangling)
mu_minus_catalog_standing   ← mu_minus_mutants             (dangling)
```

Also wired out (refresh): `detective_honest_cover_universe ← static_subsumed`.

Sinks (nothing consumes them): `profiling_result`, `detective_audit`, `detective_survivor_sign_carrier`, `detective_honest_cover_universe` (declared outputs: the consumer is outside the model) and three orphans below.

## C. Orphans and unwired code (the reveal)

Checked by `ast` reference scan across Wesker, Detective, Uroboros and Wesker's tests.

**C1. Slice-3 Task W product: one external reader, one test-only orphan.**
- **`ProfilingResult.static_subsumed`** (`engine.py:703`, emitted at `engine.py:1024`, set at `engine.py:10865` and `12165`). Its docstring says "carried whole so a merge and Detective read one set". **Detective reads it** (refresh; not true when this file was first written): `Detective/converge.py:3167-3172` passes `frozenset(getattr(final_result, "static_subsumed", None) or {})` to `exact_minimal_cover_2axis`, so statically subsumed ids are not obligations in the minimum cover (slice 3 Task D, §13; Detective commit `fba502a`). A missing or empty set (older engine) reads as empty. The scan finds no reader in Uroboros, and none in Wesker's shard merge (`shards.py`, `action.py`). The only in-package reader is `ProfilingResult.distinct_obligations`.
- **`ProfilingResult.distinct_obligations`** (`engine.py:840`) → `subsumption.distinct_obligations` (`subsumption.py:69`). Emitted in `to_dict` (`engine.py:1022`); read by no production code anywhere (a test-only orphan: only `tests/test_static_subsumption_fold.py`). It is the only place inside Wesker where the static set changes a number, and that number has no production consumer; Detective's cover reads the raw `static_subsumed` set instead.
- **`empirical_redundancy_groups`** (`engine.py:828`, emitted at `1058`): presentation only; no production reader.

Consequence: Task W marks mutants; **Wesker itself changes no behaviour on the mark**, and the one downstream behaviour change is Detective's minimum-cover universe. Marked mutants are still generated, still measured (`static_subsumption` is called after `generate_mutants` and before the shard slice, `engine.py:9910`), and still counted in `total_mutants`, `universe_size`, `survivor_records`. That is as ruled ("mark, don't shrink"), but inside Wesker the marks are an annotation. Detective's cover reads them (`converge.py:3172`); Wesker's own `distinct_obligations` does not reach production.

**C2. Code with no production caller.**
- `run_function_sampling` (`engine.py:9003`): exported in `__init__.py`, no caller in Wesker, Detective or tests-as-production. A third measurement loop that nothing runs.
- `extract_boundary_inputs` (`engine.py:5816`) and `BoundaryInput`: exported only. `boundary_input_rows` (`engine.py:11007`) is reached via `check_equivalent`, but `extract_boundary_inputs` itself has no caller.
- `greedy_coverage_guarantee` (`engine.py:10989`): no Wesker caller; Detective's `converge.py:3280` uses it. Wired, but only from the consumer side.
- `MU_MINUS_CATALOG` (`mu_minus.py:237`): its only production reader is `policy.py:619`, which lists `partial`/`unsupported` rows in the policy manifest. It does **not** drive generation. Generation is driven by `_OUTPUT_SUB_MODES` and sibling tables in `engine.py`; `operator_of` (`mu_minus.py:469`, called at `engine.py:3800`, `3907`) maps a mode to the catalog name afterwards. The catalog is descriptive, not generative (consistent with `docs/CODE_MAP.md` section E).
- `profile_function` (`ci.py:1380`) has no code caller in Wesker, Detective or Uroboros (scan: 0 references); it is named only in comments (`engine.py:11612`, `12029`, `Detective/engine.py:10`), where it is described as part of a chain `profile_function` -> `profile_file` -> `profile_codebase`. That chain runs the other way in the code: `profile_codebase` calls `profile_file`, nothing calls `profile_function`.

**C3. Present only on one path.** `prioritize_categories`, `dof_universe`, `check_equivalent`, `coverage_floor` live only on Path W (`run_function_converged`). Detective's Path D (`run_function_profiling`) bypasses them. So on the path the thesis consumer actually takes, `dof_total` is not set by the profiling result at `engine.py:10855` (it is set on the converged result), and equivalence is Detective's own `equivalence.py`, not Wesker's `check_equivalent`.

## D. Key values: real producers and consumers

| Value | Producer | Consumers |
|---|---|---|
| `Mutant` list | `generate_mutants` `engine.py:5617` | `run_function_profiling` (`engine.py:9898`), `run_function_converged` (`11581`), `run_function_sampling` (`9030`); Detective re-calls it (`Detective/engine.py:1597`, `3950`, `3972`, `plan.py:90`) |
| `Mutant.operator` / `.mode` | `_generate_output_perturbations`, `_generate_output_wrappers` via `mu_minus.operator_of` (`engine.py:3800`, `3907`); "" for μ⁺ | the six record builders (`engine.py:10215`, `10309`, `10336`, `10606`, `11713`, `11956`) |
| `Mutant.polarity` | property: `negative` iff category is `OUTPUT` (`engine.py:230`) | record builders (same sites); `subsumption._dominated_ids` (`subsumption.py:310`) groups within one polarity |
| survivor record `{mutant_id, polarity, operator, mode}` | `run_function_profiling` | `Detective/engine.py:3661` (`_sign_of`), `4073` → `Detective/equivalence.py:2447–2517`, `2709` (the unclassified sign carrier). This is the wired μ⁻ flow |
| `kill_matrix` | `run_function_profiling` / `converged` | `Detective/audit.py` (`573–694`, `1466`), `Wesker.subsumption.redundancy_groups` |
| `universe_size` | `estimate_universe_size` `engine.py:10935` | `policy.py:444`, `filter.py:178–188`, `engine.py:11467`, `Detective/converge.py:3199` |
| `static_subsumed` | `static_subsumption` `subsumption.py:317` | `ProfilingResult.distinct_obligations` (test-only) and `Detective/converge.py:3167-3172` → `exact_minimal_cover_2axis` (see C1) |
| categories set | `filter_categories` `filter.py:93` | `ci.py:1343`, `1436`; `Detective/engine.py:1212`, `1596`, `plan.py:86–90` |
| policy id | `mutation_policy()` `policy.py` | `action.py:1167–1175`, `Detective/verdict_cache.py:245–250` (cache key) |

## E. μ± generation: realized versus claimed

**Realized.**
- Generation happens in one function, `generate_mutants`, and it does produce both signs: μ⁺ from the mutator classes and μ⁻ (category `OUTPUT`) from Form A / Form B. Each carries `polarity`, and μ⁻ also carries `operator` and `mode`.
- The sign reaches the consumer: survivor records → `Detective._sign_of` → the equivalence carrier. That is the only path on which Wesker's sign is read downstream.

**Claimed but not realized in the dataflow.**
1. **μ⁻ is opt-in.** `filter_categories(..., two_sign=False)` by default (`filter.py:93`). Unless a caller passes `two_sign=True` (Detective forwards its own `two_sign` option, default False, `Detective/engine.py:1212`), no μ⁻ mutant exists. Wesker's own Path W (`ci.py:1343`, `1436`) calls `filter_categories(func_node)` with no `two_sign`, so **Wesker run by itself never generates μ⁻**.
2. **There is no "distinction" object.** What Wesker generates is a mutant, not a candidate distinction. The pairing of μ⁺ and μ⁻ is a property (`polarity`), and the only structure over the generated set is `static_subsumed` (marked; read by Detective's cover, C1) and `empirical_redundancy_groups` (presentation, unread, C1). Selecting among distinctions (σ(R)) therefore cannot be a Wesker output today: Detective consumes `static_subsumed` to exclude subsumed ids from the cover universe, but nothing ranks mutants by distinct obligations (`distinct_obligations` is test-only).
3. **The catalog is a table, not the generator** (C2): the operators μ⁻ is said to realize (`MU_MINUS_CATALOG`, 38 rows) do not decide what `generate_mutants` produces.
4. **Two measurement loops.** The full "generate → measure → kill → equivalence → coverage" loop described by the converged path is not the loop Detective runs. Where a spec places a computation "in Wesker", it must say which loop: `run_function_converged` (own CLI) or `run_function_profiling` (Detective's).
5. **Task W's output has one external reader** (C1): Detective's cover (`converge.py:3167-3172`). The "a merge ... read one set" half of the `engine.py:1023` comment is still unrealized: no shard merge reads it.

## F. Not covered

Hamilton models only the core transforms (a 27-function sketch, not all 816 symbols). Not modelled: `isolation`/`memory_guard`/`monitoring` containment, `trace_cache` persistence, `shards` planning, SARIF export, the `_isolated_worker` process boundary. These are on the path from input to output but are infrastructure for stage 8, not separate flows. `docs/CODE_MAP.md` (name-count orphans) is consistent with C2; this document supersedes its "hamilton does not apply" line for the core path.
